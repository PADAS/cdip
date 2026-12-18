import uuid

from rest_framework import permissions

from activity_log.models import ActivityLog
from core.enums import RoleChoices
from accounts.models import AccountProfileOrganization
from integrations import provider_views
from integrations.models import Integration, Route


def get_user_role_in_org(user_id, org_id):
    """
    Helper function to check which is the role of a user in a given org.
    return one of core.enums.RoleChoices
    """
    org_profiles = AccountProfileOrganization.objects.filter(accountprofile__user__id=user_id, organization__id=org_id)
    return org_profiles.last().role if org_profiles else None


class IsSuperuser(permissions.BasePermission):
    """
    Superusers can see everything and edit or delete anything.
    """
    def has_permission(self, request, view):
        return request.user.is_superuser if request.user else False

    def has_object_permission(self, request, view, obj):
        return self.has_permission(request, view)


def _request_data_get(request, key):
    """`request.data.get` when the body is a mapping; None otherwise.

    A JSON top-level array (or number, or string) makes `request.data` a
    list/number/string — `.get` on it raises AttributeError, which
    otherwise bubbles up as a 500 from the permission layer.
    """
    data = getattr(request, "data", None)
    if isinstance(data, dict):
        return data.get(key)
    return None


def get_user_org(request, view) -> str:
    context = request.parser_context["kwargs"]
    if view.basename == "organizations":
        org_id = context.get("pk")
    elif view.basename == "members":
        org_id = context.get("organization_pk")
    elif view.basename == "integrations":
        if "owner" in request.data:  # New integration
            org_id = request.data.get("owner")
        elif integration_id := context.get("pk"):  # Updating existent integration
            org_id = str(Integration.objects.get(id=integration_id).owner.id)
        else:
            org_id = None
    elif view.basename == "actions":
        if integration_id := context.get("integration_pk"):
            org_id = str(Integration.objects.get(id=integration_id).owner.id)
        else:
            org_id = None
    elif view.basename == "integration-types" and view.action == "execute_reference_action":
        # There's no saved integration row yet — authz keys on `owner`, the
        # workspace the caller intends to create the integration in. Validate
        # the UUID here so a malformed value results in a clean 403 rather
        # than a 500 from the ORM filter downstream. `uuid.UUID(non-string)`
        # raises AttributeError (via .replace() on the input), not ValueError,
        # so a body of `{"owner": 123}` or `{"owner": true}` would otherwise
        # escape as a 500; coerce to str and catch the wider set.
        raw_owner = _request_data_get(request, "owner")
        try:
            org_id = str(uuid.UUID(str(raw_owner))) if raw_owner else None
        except (ValueError, TypeError, AttributeError):
            org_id = None
    elif view.basename == "connections":
        integration_id = request.data.get("pk")
        org_id = str(Integration.objects.get(id=integration_id).owner.id) if integration_id else None
    elif view.basename == "sources":
        # Reachable now that sources can be created: the provider id arrives in the request
        # body, so a missing, malformed or unknown value must resolve to "no organization"
        # — and therefore a clean 403 — instead of raising out of the permission layer as a
        # 500. `uuid.UUID(non-string)` raises AttributeError rather than ValueError, so a
        # body of `{"provider": 123}` needs the wider except as well.
        raw_provider = _request_data_get(request, "provider")
        try:
            provider_id = str(uuid.UUID(str(raw_provider))) if raw_provider else None
        except (ValueError, TypeError, AttributeError):
            provider_id = None
        provider = Integration.objects.filter(id=provider_id).first() if provider_id else None
        org_id = str(provider.owner_id) if provider else None
    elif view.basename == "filters":
        # Nested under routes, so authz keys on the parent route. Guarded the same way as
        # the sources branch: an unknown or malformed route id resolves to "no organization"
        # and a 403, rather than raising out of the permission layer.
        raw_route_id = context.get("route_pk")
        try:
            route_id = str(uuid.UUID(str(raw_route_id))) if raw_route_id else None
        except (ValueError, TypeError, AttributeError):
            route_id = None
        route = Route.objects.filter(id=route_id).first() if route_id else None
        org_id = str(route.owner_id) if route else None
    elif view.basename == "routes":
        if view.action in ["switch_group", "edit_group_settings"]:
            # The group belongs to a provider, so authz keys on the provider's organization,
            # which can differ from the owner of the route that was addressed.
            try:
                route = Route.objects.filter(id=uuid.UUID(str(context.get("pk")))).first()
            except (ValueError, TypeError, AttributeError):
                route = None
            group_provider = None
            if route and route.provider_id:
                group_provider = route.destination if provider_views.return_of(route) else route.provider
            org_id = str(group_provider.owner_id) if group_provider else None
        elif view.action in ["retrieve", "update", "partial_update", "destroy", "delete_configuration"]:
            route_id = context.get("pk")
            org_id = str(Route.objects.get(id=route_id).owner.id) if route_id else None
        elif request.data.get("owner"):
            org_id = request.data.get("owner")  # Create or Update
        else:
            # An arrow without an explicit owner belongs to the organization of its
            # provider, or of its destination while it is a draft without a provider.
            org_id = None
            for key in ("provider", "destination"):
                raw = _request_data_get(request, key)
                try:
                    integration_id = str(uuid.UUID(str(raw))) if raw else None
                except (ValueError, TypeError, AttributeError):
                    integration_id = None
                integration = Integration.objects.filter(id=integration_id).first() if integration_id else None
                if integration:
                    org_id = str(integration.owner_id)
                    break
    elif view.basename == "logs" and (log_id := context.get("pk")):
        # log_id = context.get("pk")
        log = ActivityLog.objects.get(id=log_id) if log_id else None
        org_id = str(log.integration.owner.id) if log and log.integration else None
    else:  # Can't relate this user with an organization
        org_id = None
    return org_id


class IsOrgAdmin(permissions.BasePermission):
    """
    Organization admin can do anything within the organizations they belong.
    But they cannot create or delete organizations
    """

    org_admin_allowed_actions = {
        "organizations": ["list", "retrieve", "update", "partial_update"],
        "members": ["list", "invite", "retrieve", "update", "partial_update", "remove"],
        "integrations": ["list", "create", "retrieve", "update", "partial_update", "destroy"],
        "integration-types": ["execute_reference_action"],
        "actions": ["execute"],
        "sources": ["list", "create", "retrieve", "update", "partial_update", "destroy"],
        "routes": ["list", "create", "retrieve", "update", "partial_update", "destroy", "delete_configuration",
                   "switch_group", "edit_group_settings"],
        "filters": ["list", "create", "retrieve", "update", "partial_update", "destroy", "sources"],
        "logs": ["list", "retrieve", "revert"]
    }

    def has_permission(self, request, view):
        # Read operations are allowed and scope is limited in the view's queryset
        if request.method in permissions.SAFE_METHODS:
            return True
        # For write operations check that the user is an admin in this organization
        org_id = get_user_org(request, view)
        if not org_id:
            return False
        # Get the user role within the organization
        role = get_user_role_in_org(user_id=request.user.id, org_id=org_id)
        if role != RoleChoices.ADMIN.value:
            return False  # It's not an admin in this org

        return view.action in self.org_admin_allowed_actions.get(view.basename, [])

    def has_object_permission(self, request, view, obj):
        return self.has_permission(request, view)


class IsOrgViewer(permissions.BasePermission):
    """
    Viewers can only do read operations (list, get details, options..)
    """
    def has_permission(self, request, view):
        # Check that the user is a viewer in this organization
        org_id = get_user_org(request, view)
        if not org_id:
            return False
        role = get_user_role_in_org(user_id=request.user.id, org_id=org_id)
        if role != RoleChoices.VIEWER.value:
            return False
        # Can do read only operations
        return request.method in permissions.SAFE_METHODS

    def has_object_permission(self, request, view, obj):
        return self.has_permission(request, view)
