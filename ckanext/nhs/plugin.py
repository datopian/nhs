from flask import Blueprint
import ckan.plugins as plugins
import ckan.plugins.toolkit as toolkit
from ckanext.nhs import access_stats, helpers
from ckanext.nhs.following import follow_group
from ckan.lib.plugins import DefaultTranslation
from ckan.views.group import register_group_plugin_rules
from ckanext.nhs.controller import (
    followed_datasets,
    followed_organizations,
    SelfDelete,
    ReportDataset,
    ManagementController,
    copy_data_dict,
    org_redirect,
    ExtractUsersAPI,
    ExtractActivityAPI,
    ExtractAircanErrorsAPI,
    ExtractAccessAPI,
)
from ckanext.nhs import validators
from flask import copy_current_request_context, redirect

from ckanext.datastore.backend import (
    DatastoreException,
    _parse_sort_clause,
    DatastoreBackend,
)
from ckanext.nhs.backend.postgres import NHSDatastorePostgresqlBackend
import ckan.model as model
import ckan.logic as logic
import datetime
from ckan.common import ungettext
import logging
import re
from urllib.parse import quote
import ckan.authz as authz
from ckan.common import _
from pathlib import Path
from types import SimpleNamespace
from jinja2 import Environment, FileSystemLoader, select_autoescape

log = logging.getLogger(__name__)
access_log = logging.getLogger("ckanext.nhs.access")


_STATIC_PATH_PREFIXES = ("/base/", "/webassets/", "/fanstatic/", "/images/")
_STATIC_PATH_SUFFIXES = (
    ".js", ".css", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".ico", ".woff", ".woff2", ".ttf", ".eot",
)


def _is_static_asset(path):
    """True for CSS/JS/image/font requests that aren't useful signal here.

    Every one of these is otherwise indistinguishable "browsing" traffic to
    the after_app_request hook below, but the ingress routes *all* paths
    (including static assets) to the CKAN service - a single page view can
    trigger dozens of these, which would drown out the meaningful page/API
    hits in the access log Kate's monthly report reads from (issue #257).
    """
    return path.startswith(_STATIC_PATH_PREFIXES) or path.endswith(_STATIC_PATH_SUFFIXES)


def _resolve_identity(user, has_auth_header):
    """Work out who made a request and how, for identity-tagged access logs.

    `user` is the username CKAN resolved for the request (falsy if
    anonymous). `has_auth_header` says whether the request carried an
    Authorization header, which is how API tokens are presented - this is
    what lets us tell scripted/API traffic apart from a person's browser
    session, since source IP alone isn't reliable (NAT/VPN puts many staff
    behind one address, see issue #257).
    """
    if has_auth_header:
        return (user or "unknown", "token")
    if user:
        return (user, "session")
    return ("anonymous", "anonymous")


def _log_safe(value):
    """Make a request-controlled value safe to write into one log line.

    ``request.path`` is URL-decoded, so a request for ``/x%0Aidentity=admin``
    would otherwise put a second, forged "identity=admin" line into the access
    log this report is built from. Percent-encoding anything outside printable
    ASCII (newlines, spaces, control and non-ASCII characters) keeps it to one
    line and leaves ordinary paths unchanged.
    """
    return quote(str(value), safe="/:@!$&'()*+,;=-._~")


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class RejectControlCharsInPath(object):
    """WSGI wrapper: answer 400 when the URL path holds control characters.

    The server hands us the URL-decoded path, and CKAN core writes it unchanged
    into its own request log ("... render time ..."), so ``/x%0Aidentity=admin``
    would put a forged line in the logs (ODP #257). No real request has a
    newline, tab or other control character in its path, so it is refused
    before Flask, core or our hook can log it.
    """

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        if _CONTROL_CHARS.search(environ.get("PATH_INFO", "")):
            body = b"Bad request"
            start_response("400 Bad Request", [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Content-Length", str(len(body))),
            ])
            return [body]
        return self.app(environ, start_response)


def _log_request_identity(response):
    """Flask after_app_request hook: tag every request with who made it."""
    try:
        if _is_static_asset(toolkit.request.path):
            return response
        has_auth_header = bool(toolkit.request.headers.get("Authorization"))
        identity, auth_method = _resolve_identity(toolkit.g.user, has_auth_header)
        access_log.info(
            "identity=%s auth_method=%s method=%s path=%s status=%s",
            _log_safe(identity),
            auth_method,
            toolkit.request.method,
            _log_safe(toolkit.request.path),
            response.status_code,
        )
        # Daily per-identity summary behind /api/extract-access (ODP #257).
        access_stats.record(toolkit.g.user, has_auth_header, response.status_code)
    except Exception:
        log.exception("Failed to record request identity for access log")
    return response


@toolkit.chained_action
def package_create(original_action, context, data_dict):
    if not data_dict.get("made_public"):
        data_dict["made_public"] = datetime.datetime.utcnow().date().isoformat()

    return original_action(context, data_dict)


@toolkit.auth_allow_anonymous_access
def auth_organization_show(context, data_dict):
    return {'success': True}

def auth_resource_show(context, data_dict):
    log.info('Running inside the NHS Extension')
    user = context.get('user')
    resource = model.Resource.get(data_dict['id'])

    # check authentication against package
    assert resource.package_id
    pkg = model.Package.get(resource.package_id)
    if not pkg:
        raise logic.NotFound(_('No package found for this resource, cannot check auth.'))

    pkg_dict = {'id': pkg.id}
    authorized = authz.is_authorized('package_show', context, pkg_dict).get('success')

    if not authorized:
        return {'success': False, 'msg': _('User %s not authorized to read resource %s') % (user, resource.id)}
    else:
        return {'success': True}


class NHSPlugin(plugins.SingletonPlugin, DefaultTranslation):
    plugins.implements(plugins.ITemplateHelpers)
    plugins.implements(plugins.ITranslation)
    plugins.implements(plugins.IConfigurer)
    plugins.implements(plugins.IPackageController, inherit=True)
    plugins.implements(plugins.IResourceController, inherit=True)
    plugins.implements(plugins.IFacets, inherit=True)
    plugins.implements(plugins.IBlueprint)
    plugins.implements(plugins.IMiddleware)
    plugins.implements(plugins.IConfigDeclaration)
    plugins.implements(plugins.IValidators)
    plugins.implements(plugins.IAuthFunctions)
    plugins.implements(plugins.IActions)

    # IConfigDeclaration
    def declare_config_options(self, declaration, key):
        # Declared so reading it is silent: CKAN logs a warning on every
        # config.get() of an undeclared option, which here is once per request.
        declaration.declare(
            key.ckanext.nhs.access_tracked_identities, access_stats.DEFAULT_TRACKED
        ).set_description(
            "Space or comma separated user names that /api/extract-access "
            "counts by name (ODP #257); all other users share three buckets."
        )

    # IMiddleware
    def make_middleware(self, app, config):
        app.wsgi_app = RejectControlCharsInPath(app.wsgi_app)
        return app

    def make_error_log_middleware(self, app, config):
        return app

    # IConfigurer
    def update_config(self, config_):
        toolkit.add_template_directory(config_, "templates")
        toolkit.add_public_directory(config_, "public")
        toolkit.add_resource("assets", "nhs")

    def get_auth_functions(self):
        return {
            'organization_show': auth_organization_show
        }

    def get_actions(self):
        return {"package_create": package_create, "follow_group": follow_group}

    # ITemplateHelpers
    def get_helpers(self):
        """
        Define custom helpers (or override existing ones).
        Available as h.{helper-name}() in templates.
        """
        return {
            "get_resources_list": helpers.get_resources_list,
            "get_resources_list_dropdown": helpers.get_resource_list_dropdown,
            "get_dataset_data_dictionary": helpers.get_dataset_data_dictionary,
            "get_resource_data_dictionary": helpers.get_resource_data_dictionary,
            "get_latest_themes": helpers.get_latest_themes,
            "get_themes": helpers.get_themes,
            "get_latest_datasets": helpers.get_latest_datasets,
            "get_latest_resources": helpers.get_latest_resources,
            "get_random_resource_field": helpers.get_random_resource_field,
            "get_datastore_resource_fields": helpers.get_datastore_resource_fields,
            "get_cookie_control_config": helpers.get_cookie_control_config,
            "get_googleanalytics_config": helpers.get_googleanalytics_config,
            "resource_view_get_fields": helpers.resource_view_get_fields,
            "resource_convert_schema": helpers.resource_convert_schema,
            "get_dataset_report_type": helpers.get_dataset_report_type,
            "less_than_24_hours_ago": helpers.is_less_than_24_hours_ago,
            "API_enabled": helpers.API_enabled,
            "get_foi_org_id": helpers.get_foi_org_id,
            "is_dataset_search_page": helpers.is_dataset_search_page,
            "show_foi_in_dataset_search": helpers.show_foi_in_dataset_search,
            "is_foi_dataset": helpers.is_foi_dataset,
            "get_recaptcha_site_key": helpers.get_recaptcha_site_key,
            "get_signed_url": helpers.get_signed_url,
            "get_config_value": helpers.get_config_value,
            "get_resource_row_count": helpers.get_resource_row_count,
            "get_popular_tags": helpers.get_popular_tags,
            "get_issue_comment_activity_list": helpers.get_issue_comment_activity_list,
            "get_organization_id_from_path": helpers.get_organization_id_from_path,
            'decode_unicode': helpers.decode_unicode,
            'gtm_id': helpers.gtm_id,
            'get_plain_text_excerpt': helpers.get_plain_text_excerpt,
            'resource_is_public': helpers.resource_is_public,
        }

    # IRoutes method has been converted to IBlueprint

    # IBlueprint
    def get_blueprint(self):
        """Return a Flask Blueprint object to be registered by the app."""
        # Create Blueprint for plugin
        blueprint = Blueprint("nhs", __name__)
        blueprint.template_folder = "templates"

        # Tag every request (not just this blueprint's routes) with the
        # authenticated identity that made it, for issue #257.
        blueprint.after_app_request(_log_request_identity)

        # Add plugin url rules to Blueprint object
        blueprint.add_url_rule(
            "/dashboard/followed/datasets", view_func=followed_datasets
        )
        blueprint.add_url_rule(
            "/dashboard/followed/organizations", view_func=followed_organizations
        )
        blueprint.add_url_rule(
            "/user/me/delete/<id>", view_func=SelfDelete.as_view("self_delete")
        )
        blueprint.add_url_rule(
            "/dataset/<id>/report", view_func=ReportDataset.as_view("report_dataset")
        )

        blueprint.add_url_rule(
            "/dashboard/management",
            view_func=ManagementController.as_view("management"),
        )

        blueprint.add_url_rule(
            "/api/extract-users",
            view_func=ExtractUsersAPI.as_view("extract_users_api"),
        )

        blueprint.add_url_rule(
            "/api/extract-activity",
            view_func=ExtractActivityAPI.as_view("extract_activity_api"),
        )

        blueprint.add_url_rule(
            "/api/extract-access",
            view_func=ExtractAccessAPI.as_view("extract_access_api"),
        )

        blueprint.add_url_rule(
            "/api/extract-aircan-errors",
            view_func=ExtractAircanErrorsAPI.as_view("extract_aircan_errors_api"),
        )
        
        blueprint.add_url_rule(
            "/dataset/<id>/dictionary/<target>/copy",
            view_func=copy_data_dict
        )
        
        # Add permanent redirects from IRoutes
        @blueprint.route("/group")
        def redirect_group():
            return redirect("/", code=301)
            
        @blueprint.route("/group/<url>")
        def redirect_group_url(url):
            return redirect("/", code=301)
            
        @blueprint.route("/dataset/groups/<url>")
        def redirect_dataset_groups(url):
            query_string = toolkit.request.query_string.decode("utf-8")
            return redirect(f"/dataset/{url}?{query_string}", code=301)
            
        # Routes for FOI package controller
        blueprint.add_url_rule(
            "/foi-responses",
            endpoint="foi-responses",
            view_func=lambda: redirect("/organization/freedom-of-information-disclosure-log")
        )
                
        # Theme routes (previously using NhsOrganizationController)
        # These routes will now use the core organization controller via redirection to maintain functionality
        # in CKAN 2.11 while keeping the /theme URL structure
        theme = Blueprint(u'theme', __name__, url_prefix=u'/theme',
                  url_defaults={u'group_type': u'organization',
                                u'is_organization': True})
        register_group_plugin_rules(theme)
        return [blueprint, theme]

    # IValidators
    def get_validators(self):
        return {"upload_to_datastore": validators.upload_to_datastore}

    # IFacets
    def dataset_facets(self, facets_dict, package_type):
        """
        Override core search fasets for datasets
        """
        from collections import OrderedDict

        facets_dict = OrderedDict({})
        facets_dict["organization"] = "Themes"
        facets_dict["tags"] = "Tags"
        facets_dict["res_format"] = "Formats"
        facets_dict["license_id"] = "Licence" # Changed word due british spelling
        return facets_dict

    def organization_facets(self, facets_dict, organization_type, package_type):
        """
        Override core search fasets for organization
        """
        from collections import OrderedDict

        facets_dict = OrderedDict({})
        facets_dict["organization"] = "Themes"
        facets_dict["tags"] = "Tags"
        facets_dict["res_format"] = "Formats"
        facets_dict["license_id"] = "Licence" # Changed word due british spelling
        return facets_dict

    # IPackageController
    def before_dataset_search(self, search_params):
        if toolkit.request.path.startswith('/theme/'):
            search_params["include_drafts"] = True # In ckan 2.11 this allows to see draft versions. For users own draft datasets, for admin any drafts
        
        if "fq" not in search_params:
            search_params["fq"] = ""

        # Exclude FOI data from /dataset pages, except on the main search page
        # unless the user unticked "Include FOI responses"
        show_foi = (helpers.is_dataset_search_page()
                    and helpers.show_foi_in_dataset_search())
        if toolkit.request.path.startswith("/dataset") and not show_foi:
            foi_filter = "!(organization:freedom-of-information-disclosure-log)"
            if search_params["fq"].strip():  
                search_params["fq"] += " " + foi_filter
            else:
                search_params["fq"] = foi_filter
        
        # show only foi data in a FOI seprate page
        # currently this route does not exist
        # moved to organization/freedom-of-information-disclosure-log

        # elif toolkit.request.path.startswith("/foi-responses"):
        #     search_params[
        #         "fq"
        #     ] += " (organization:freedom-of-information-disclosure-log)"
        # log.info(f"result key is {search_params['fq']}")
        
        return search_params

    def before_resource_show(self, resource):
        if resource and resource.get("zip_url") and resource.get("zip_url") != "None":
            zip_url = resource.get("zip_url")
            url_parts = zip_url.split(".zip", 1)
            if len(url_parts) == 1:
                url_parts = zip_url.split(".ZIP", 1)
            url_before_zip = url_parts[0] + (
                ".zip" if ".zip" in zip_url else (".ZIP" if ".ZIP" in zip_url else "")
            )
            resource["zip_url"] = helpers.get_signed_url(url_before_zip)
        return resource


#class NHSDatastorePlugin(plugins.SingletonPlugin):
#    plugins.implements(plugins.IConfigurer)
#    plugins.implements(plugins.IConfigurable)
#    plugins.implements(plugins.IDomainObjectModification)
#    plugins.implements(plugins.IDatastoreBackend)
#
#    # IDatastoreBackend
#
#    def register_backends(self):
#        return {
#            "postgresql": NHSDatastorePostgresqlBackend,
#            "postgres": NHSDatastorePostgresqlBackend,
#        }
#
#    # IConfigurer
#
#    def update_config(self, config_):
#        NHSDatastorePostgresqlBackend.register_backends()
#        NHSDatastorePostgresqlBackend.set_active_backend(config_)
#
#        templates_base = config_.get("ckan.base_templates_folder")
#
#        toolkit.add_template_directory(config_, templates_base)
#        self.backend = NHSDatastorePostgresqlBackend.get_active_backend()
#
#    def configure(self, config_):
#        self.config = config_
#        self.backend.configure(config_)

def _render_nhs_activity_notification(template_name, extra_vars=None):
    def _safe_gettext(message):
        try:
            return _(message)
        except RuntimeError:
            return message

    def _safe_ungettext(singular, plural, number):
        try:
            return ungettext(singular, plural, number)
        except RuntimeError:
            return singular if number == 1 else plural

    templates_path = Path(__file__).resolve().parent / "templates"
    env = Environment(
        loader=FileSystemLoader(str(templates_path)),
        autoescape=select_autoescape(["html", "xml"]),
    )

    context = {
        "_": _safe_gettext,
        "ungettext": _safe_ungettext,
        "g": SimpleNamespace(
            site_title=toolkit.config.get("ckan.site_title", ""),
            site_url=toolkit.config.get("ckan.site_url", ""),
        ),
    }
    if extra_vars:
        context.update(extra_vars)

    return env.get_template(template_name).render(**context)


def _notifications_for_nhs_activities(
    activities, new_package_activity, new_resource_activity, user_dict
):
    """Return one or more email notifications covering the given activities.
    This function handles grouping multiple activities into a single digest
    email.
    :param activities: the activities to consider
    :type activities: list of activity dicts like those returned by
        ckan.logic.action.get.dashboard_activity_list()
    :returns: a list of email notifications
    :rtype: list of dicts each with keys 'subject' and 'body'
    """
    if not (new_package_activity or new_resource_activity):
        return []

    if not user_dict.get("activity_streams_email_notifications"):
        return []

    # We just group all activities into a single "new activity" email that
    # doesn't say anything about _what_ new activities they are.
    # TODO: Here we could generate some smarter content for the emails e.g.
    # say something about the contents of the activities, or single out
    # certain types of activity to be sent in their own individual emails,
    # etc.

    subject = "New data added to NHSBSA Open Data Portal"

    body = _render_nhs_activity_notification(
        "activity_streams/activity_stream_email_resource_notifications.html",
        extra_vars={
            "pkg_activities": new_package_activity,
            "resource_activities": new_resource_activity,
        },
    )

    notifications = [{"subject": subject, "body": body}]

    return notifications


def _notifications_from_nhs_dashboard_activity_list(user_dict, since):
    """Return any email notifications from the given user's dashboard activity
    list since `since`.
    
    Updated for CKAN 2.9+ where activity_detail_list was removed.
    Activity data is now embedded directly in the activity object.
    """
    # Get the user's dashboard activity stream.
    context = {"model": model, "session": model.Session, "user": user_dict["id"]}
    activity_list = logic.get_action("dashboard_activity_list")(context, {})
    
    # Filter out the user's own activities, so they don't get an email every
    # time they themselves do something (we are not Trac).
    activity_list = [
        activity for activity in activity_list if activity["user_id"] != user_dict["id"]
    ]
    
    # Filter out the old activities.
    strptime = datetime.datetime.strptime
    fmt = "%Y-%m-%dT%H:%M:%S.%f"
    activity_list = [
        activity
        for activity in activity_list
        if strptime(activity["timestamp"], fmt) > since
    ]

    new_resource_activity = []
    new_package_activity = []
    
    for activity in activity_list:
        activity_type = activity.get("activity_type", "")
        
        # In CKAN 2.9+, activity_type is a string like "new package", "changed package", etc.
        if activity_type == "new package":
            # Package data is in activity["data"]["package"]
            package_data = activity.get("data", {}).get("package", {})
            if package_data:
                new_package_activity.append({
                    "activity_type": "new",
                    "object_type": "Package",
                    "data": {"package": package_data}
                })
        
        elif activity_type == "new resource":
            # Resource data is in activity["data"]["resource"]
            resource_data = activity.get("data", {}).get("resource", {})
            if resource_data:
                # Get package name for the resource
                package_id = resource_data.get("package_id")
                if package_id:
                    try:
                        pkg = logic.get_action("package_show")(
                            context, {"id": package_id}
                        )
                        resource_data["pkg_name"] = pkg.get("name", "")
                    except Exception:
                        resource_data["pkg_name"] = ""
                
                new_resource_activity.append({
                    "activity_type": "new",
                    "object_type": "Resource",
                    "data": {"resource": resource_data}
                })

    return _notifications_for_nhs_activities(
        activity_list, new_package_activity, new_resource_activity, user_dict
    )
