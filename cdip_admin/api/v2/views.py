import uuid

import django_filters
from django.contrib.postgres.aggregates import ArrayAgg
from django.db import IntegrityError, transaction
from django.db.models import Case, CharField, Count, F, Prefetch, Q, Subquery, Value, When
from rest_framework.permissions import IsAuthenticated

from activity_log.models import ActivityLog
from integrations.models import Route, get_user_integrations_qs, get_integrations_owners_qs, get_user_sources_qs, \
    get_user_routes_qs, GundiTrace, IntegrationAction, AmbiguousDefaultRouteError
from integrations.models import IntegrationType, Integration
from integrations import neighborhood, provider_views
# Aliased: `SourceFilter` in this module is the DRF FilterSet imported above, not the
# model of the same name.
from integrations.models import Source, SourceFilter as SourceFilterModel
from integrations.filters import UNTOUCHED_LEGACY, IntegrationFilter, ConnectionFilter, IntegrationTypeFilter, SourceFilter, RouteFilter, \
    GundiTraceFilter, ActivityLogFilter
from accounts.models import AccountProfileOrganization, EULA
from accounts.utils import remove_members_from_organization, get_user_organizations_qs
from emails.tasks import send_invite_email_task
from rest_framework import viewsets, status, mixins, generics
from rest_framework import filters as drf_filters
from rest_framework import exceptions as drf_exceptions
from rest_framework.decorators import action
from rest_framework.response import Response
from gundi_core.schemas.v2 import StreamPrefixEnum
from . import serializers as v2_serializers
from .pagination import FilterSourcesPagination, ProviderViewsPagination
from . import permissions
from . import filters as custom_filters


class UsersView(
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet
):
    """Self-service endpoint: always operates on the authenticated user
    (``get_object`` returns ``request.user``). Not for admin lookups of
    arbitrary users.
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        if self.action in ("update", "partial_update"):
            return v2_serializers.UserDetailsUpdateSerializer
        return v2_serializers.UserDetailsRetrieveSerializer

    def get_object(self):
        return self.request.user


class EULAView(
    mixins.ListModelMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint for retrieving and accepting EULA
    """
    # Authenticated users only
    permission_classes = [IsAuthenticated]
    queryset = EULA.objects.all()

    def get_serializer_class(self):
        if self.action == "accept":
            return v2_serializers.UserAgreementSerializer
        return v2_serializers.EULARetrieveSerializer

    def get_object(self):
        return EULA.objects.get_active_eula()

    # Overriden to return a single object (the active eula)
    def list(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
        except EULA.DoesNotExist:  # No active EULA
            return Response(status=status.HTTP_404_NOT_FOUND)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @action(detail=False, methods=["post", "put"])
    def accept(self, request):
        # Create a UserAgreement
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


class OrganizationView(viewsets.ModelViewSet):
    """
    An endpoint for managing organizations
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    filter_backends = [
        drf_filters.OrderingFilter,
        custom_filters.CustomizableSearchFilter
    ]
    search_fields = ["name", "description", ]
    ordering_fields = ['id', 'name']
    ordering = ['id']

    def get_serializer_class(self):
        return v2_serializers.OrganizationSerializer

    def get_queryset(self):
        # Return a list with the organizations that the currently authenticated user is allowed to see.
        return get_user_organizations_qs(user=self.request.user)


class MemberViewSet(viewsets.ModelViewSet):
    """
    An endpoint for managing organization members
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    filter_backends = [drf_filters.OrderingFilter]
    ordering_fields = ['id']
    ordering = ['id']

    def get_serializer_class(self):
        if self.action == "invite":
            return v2_serializers.InviteUserSerializer
        if self.action == "remove":
            return v2_serializers.RemoveMemberSerializer
        if self.action == "update":
            return v2_serializers.OrganizationMemberUpdateSerializer
        return v2_serializers.OrganizationMemberRetrieveSerializer

    def get_queryset(self):
        return AccountProfileOrganization.objects.filter(organization=self.kwargs['organization_pk'])

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)

        if getattr(instance, '_prefetched_objects_cache', None):
            # If 'prefetch_related' has been applied to a queryset, we need to
            # forcibly invalidate the prefetch cache on the instance.
            instance._prefetched_objects_cache = {}
        # Return the data which was updated
        return Response(serializer.validated_data)

    @action(detail=False, methods=['post', 'put'])
    def invite(self, request, organization_pk=None):
        """
        Invite members to an Organization
        """
        # Validations
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                serializer.errors,
                status=status.HTTP_400_BAD_REQUEST
            )
        # Add or create user
        user, created = serializer.save()
        send_invite_email_task.delay(
            user_id=user.id,
            org_id=organization_pk,
            is_new_user=created
        )
        return Response({'status': 'User invited successfully'})

    @action(detail=False, methods=['post', 'put', 'patch'], url_path="remove")
    def remove(self, request, organization_pk=None):
        """
        Invite members to an Organization
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Remove members from organization
        removed_qty = remove_members_from_organization(org_id=organization_pk, profile_ids=serializer.validated_data["member_ids"])
        return Response(data={"removed": removed_qty}, status=status.HTTP_200_OK)


class IntegrationsView(viewsets.ModelViewSet):
    """
    An endpoint for managing integrations
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    filter_backends = [
        drf_filters.OrderingFilter,
        django_filters.rest_framework.DjangoFilterBackend,
        custom_filters.CustomizableSearchFilter
    ]
    filterset_class = IntegrationFilter
    ordering_fields = ['id', 'name', 'base_url', 'type__name', 'owner__name']
    ordering = ['id']
    search_fields = ["name", "base_url", 'type__name', 'type__value', 'owner__name', '^status__status',]

    def get_serializer_class(self):
        if self.action in ["create", "update", "partial_update"]:
            return v2_serializers.IntegrationCreateUpdateSerializer
        if self.action == "urls":
            return v2_serializers.IntegrationURLSerializer
        if self.action == "owners":
            return v2_serializers.IntegrationOwnerSerializer
        if self.action == "api_key":
            return v2_serializers.IntegrationApiKeySerializer
        return v2_serializers.IntegrationRetrieveFullSerializer

    def get_queryset(self):
        # Superusers can see all
        if self.request.user.is_superuser:
            return Integration.objects.all()
        # Return the list of connections that the user is allowed to see
        return get_user_integrations_qs(user=self.request.user)

    @action(detail=False, methods=['get'])
    def urls(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    @action(detail=True, methods=['get'], url_path="api-key")
    def api_key(self, request, *args, **kwargs):
        return self.retrieve(request, *args, **kwargs)

    @action(detail=False, methods=['get'])
    def owners(self, request, *args, **kwargs):
        # Filter integrations if any filters are applied
        integrations_qs = self.filter_queryset(self.get_queryset())
        # Get the owners of those integrations
        owners_qs = get_integrations_owners_qs(integrations_qs)
        # Return a paginated response
        page = self.paginate_queryset(owners_qs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(owners_qs, many=True)
        return Response(serializer.data)


# Action types allowed on the type-level ephemeral route.
# Reference = stateless lookups; auth = credential verification.
_EPHEMERAL_SAFE_ACTION_TYPES = (
    IntegrationAction.ActionTypes.REFERENCE,
    IntegrationAction.ActionTypes.AUTHENTICATION,
)


class IntegrationTypeView(viewsets.ModelViewSet):
    """
    An endpoint for listing integration types.
    """
    queryset = IntegrationType.objects.all()
    lookup_field = "value"
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    filter_backends = [
        drf_filters.OrderingFilter,
        django_filters.rest_framework.DjangoFilterBackend,
        custom_filters.CustomizableSearchFilter
    ]
    filterset_class = IntegrationTypeFilter
    ordering_fields = ["id", "value", "name"]
    ordering = ["name"]
    search_fields = ["value", "name", "description"]

    def get_serializer_class(self):
        if self.action == "create":
            return v2_serializers.IntegrationTypeIdempotentCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return v2_serializers.IntegrationTypeUpdateSerializer
        elif self.action == "execute_reference_action":
            return v2_serializers.TypeActionExecuteSerializer
        return v2_serializers.IntegrationTypeFullSerializer

    @action(
        detail=True,
        methods=["post"],
        url_path=r"actions/(?P<action_value>[-\w]+)/execute",
        url_name="execute-reference-action",
    )
    def execute_reference_action(self, request, action_value=None, value=None):
        """Execute a reference/auth action against a draft integration. Never
        persists or logs — the payload carries user-typed credentials."""
        integration_type = self.get_object()
        integration_action = IntegrationAction.objects.filter(
            integration_type=integration_type, value=action_value,
        ).first()
        if integration_action is None:
            return Response(
                {"detail": f"Action '{action_value}' not found for integration type '{integration_type.value}'."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if integration_action.type not in _EPHEMERAL_SAFE_ACTION_TYPES:
            return Response(
                {"detail": "Only reference and auth actions can be executed on integration types."},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            response_data = integration_type.execute_reference_action_ephemeral(
                action_value=action_value,
                base_url=serializer.validated_data.get("base_url"),
                configurations=[
                    {"action_value": c["action_value"], "data": c["data"]}
                    for c in serializer.validated_data.get("configurations", [])
                ],
                config_overrides=serializer.validated_data.get("config_overrides") or {},
            )
        except ValueError as e:
            # NEVER add str(e.__cause__) — __cause__ holds the raw
            # requests.HTTPError whose repr can echo the source's response body.
            body = {"detail": str(e), "upstream_status": getattr(e, "upstream_status", None)}
            return Response(body, status=status.HTTP_502_BAD_GATEWAY)
        return Response(response_data, status=status.HTTP_200_OK)


class ConnectionsView(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint for retrieving connections
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    filter_backends = [
        drf_filters.OrderingFilter,
        django_filters.rest_framework.DjangoFilterBackend,
        custom_filters.CustomizableSearchFilter
    ]
    filterset_class = ConnectionFilter
    ordering_fields = ['id', 'name', 'base_url', 'type__name', 'owner__name']
    ordering = ['id']
    search_fields = [  # Default search fields (used in the global search box)
        "name", "base_url", 'type__name',  # Providers
        "routing_rules_by_provider__destinations__name",  # Destinations
        "routing_rules_by_provider__destinations__type__name",
        "routing_rules_by_provider__destinations__base_url",
        "owner__name",  # Organizations
        "^status__status",
        "^routing_rules_by_provider__destinations__status__status",
        # Providers whose destinations are arrows (the lists above only reach legacy routes).
        "routes_out__destination__name",
        "routes_out__destination__type__name",
        "routes_out__destination__base_url",
        "^routes_out__destination__status__status",
    ]

    def get_queryset(self):
        """
        Return the integrations used as providers in at least one route
        """
        providers = Integration.providers.all()
        if self.request.user.is_superuser:
            return providers  # Superusers can see all the providers
        # Filter providers to return only the ones that the user is allowed to see
        user_organizations = get_user_organizations_qs(user=self.request.user)
        return providers.filter(owner__in=Subquery(user_organizations.values('id')))

    def get_serializer_class(self):
        return v2_serializers.ConnectionRetrieveSerializer


class SourcesView(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint for retrieving and creating sources
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    #lookup_field = 'external_id'
    filter_backends = [
        drf_filters.OrderingFilter,
        django_filters.rest_framework.DjangoFilterBackend,
        custom_filters.CustomizableSearchFilter
    ]
    filterset_class = SourceFilter
    ordering_fields = ['external_id', 'integration__name', 'created_at', 'last_update', 'update_frequency',
                       'integration__id']
    ordering = ['external_id']
    search_fields = [  # Default search fields (used in the global search box)
        "external_id",  # Sources
        "integration__name", "integration__base_url",  # Providers
        "integration__type__name",  "integration__type__value",
        "integration__routing_rules_by_provider__destinations__name",  # Destinations
        "integration__routing_rules_by_provider__destinations__type__name",
        "integration__routing_rules_by_provider__destinations__type__value",
        "integration__routing_rules_by_provider__destinations__base_url",
        "integration__owner__name",  # Organizations
    ]

    def get_queryset(self):
        # Return a list with the devices that the currently authenticated user is allowed to see
        return get_user_sources_qs(user=self.request.user)

    def get_serializer_class(self):
        if self.action == "create":
            return v2_serializers.SourceCreateSerializer
        return v2_serializers.SourceRetrieveSerializer


class RouteFiltersView(viewsets.ModelViewSet):
    """
    An endpoint for managing the routing filters of a route
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    # Explicit ordering: the default cursor paginator falls back to `-created`, which this
    # model does not have.
    filter_backends = [drf_filters.OrderingFilter]
    ordering_fields = ["created_at", "order_number", "destination__name"]
    ordering = ["created_at"]

    def get_route(self):
        # Resolved against the user's own routes, so a route in another organization is a
        # 404 here rather than an empty filter list.
        if not hasattr(self, "_route"):
            self._route = generics.get_object_or_404(
                get_user_routes_qs(user=self.request.user), pk=self.kwargs["route_pk"]
            )
        return self._route

    def get_queryset(self):
        # Sources are not serialized inline — a filter may hold up to
        # SOURCE_FILTER_MAX_SOURCES of them — so only the count travels with the rule and
        # the list itself is paged from the `sources` action below.
        queryset = SourceFilterModel.objects.filter(
            routing_rule=self.get_route()
        ).select_related("destination")
        if self.action not in ("list", "retrieve"):
            # Annotations only on the read paths. ChangeLogMixin.save() diffs every
            # attribute it finds on the instance, so an annotated row reaching a write
            # records the aggregates as if they were edited fields, and the activity log
            # cannot serialize them.
            return queryset
        # `providers` and `excludes_default_source` describe the rule's persisted scope and
        # its sources; aggregated here rather than derived per row: a page of rules used to
        # cost two extra queries for every rule on it.
        return queryset.annotate(
            sources_count=Count("sources", distinct=True),
            provider_ids=ArrayAgg("covered_providers__id", distinct=True, default=None),
            default_source_provider_ids=ArrayAgg(
                "sources__integration_id",
                distinct=True,
                filter=Q(sources__external_id=v2_serializers.DEFAULT_SOURCE_EXTERNAL_ID),
                default=None,
            ),
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        route = self.get_route()
        context["route"] = route
        # Resolved once for the page. A rule may only name sources of the route's own
        # providers, so this covers every row on it.
        context["provider_names"] = {
            str(provider.id): provider.name for provider in route.data_providers.all()
        }
        return context

    def get_serializer_class(self):
        if self.action in ["create", "update", "partial_update"]:
            return v2_serializers.SourceFilterCreateUpdateSerializer
        return v2_serializers.SourceFilterSerializer

    @action(detail=True, methods=["get"], url_path="sources")
    def sources(self, request, route_pk=None, pk=None):
        """The devices this filter covers, paged 50 at a time."""
        queryset = self.get_object().sources.select_related("state").order_by(
            "external_id", "id"
        )
        # Instantiated here rather than set as the view's pagination_class, so the filter
        # list keeps the project-wide page size and only this sub-list defaults to 50.
        paginator = FilterSourcesPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = v2_serializers.SourceSummarySerializer(
            page, many=True, context=self.get_serializer_context()
        )
        return paginator.get_paginated_response(serializer.data)


class RoutesView(viewsets.ModelViewSet):
    """
    An endpoint for managing routes
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    filter_backends = [
        drf_filters.OrderingFilter,
        django_filters.rest_framework.DjangoFilterBackend,
        custom_filters.RouteSearchFilter
    ]
    filterset_class = RouteFilter
    ordering_fields = ['id', 'name', 'owner__name']
    ordering = ['id']
    search_fields = [  # Default search fields (used in the global search box)
        "name", "owner__name",  # Routes
        "provider__name", "destination__name",  # Arrows
        "data_providers__name",  # Providers
        "data_providers__type__name",
        "data_providers__type__value",
        "data_providers__base_url",
        "destinations__name",  # Destinations
        "destinations__type__name",
        "destinations__type__value",
        "destinations__base_url",
    ]

    def get_serializer_class(self):
        if self.action in ["create", "update", "partial_update"]:
            return v2_serializers.RouteCreateUpdateSerializer
        if self.action == "retrieve":
            return v2_serializers.RouteDetailSerializer
        return v2_serializers.RouteRetrieveFullSerializer

    def get_queryset(self):
        # Returns a list with the routes that the user is allowed to see
        queryset = provider_views.with_return_of(
            get_user_routes_qs(user=self.request.user, include_superseded=self.action == "retrieve")
        )
        if self.action == "retrieve":
            # Only the detail view serializes filters, and only these three columns are
            # read while grouping them.
            queryset = queryset.prefetch_related(
                Prefetch(
                    "source_filters__sources",
                    queryset=Source.objects.only("id", "integration_id", "external_id"),
                ),
                Prefetch(
                    "source_filters__covered_providers",
                    queryset=Integration.objects.only("id"),
                ),
            )
        return queryset

    @staticmethod
    def _include_returns(request) -> bool:
        return request.query_params.get("include_returns", "true").lower() not in ("false", "0")

    def list(self, request, *args, **kwargs):
        # Three readings of the same collection. With `integration_id` it is the routes
        # around one integration, for the flow map. With a provider, destination or id
        # filter it is the flat list those filters have always returned. Otherwise it is one
        # provider view per provider, so a page never splits a provider's routes.
        if "integration_id" in request.query_params:
            return self._list_around_integration(request)
        include_returns = self._include_returns(request)
        # `view=flat` keeps the one-page-of-routes answer for clients that never learned the
        # provider views; `view=provider` forces the grouped answer even with filters.
        filtered = any(request.query_params.get(key) for key in RouteFilter.base_filters)
        if request.query_params.get("view") == "flat" or (
            request.query_params.get("view") != "provider" and filtered
        ):
            queryset = self.filter_queryset(self.get_queryset())
            if not include_returns:
                queryset = queryset.filter(return_of_id__isnull=True)
            page = self.paginate_queryset(queryset)
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return self._list_by_provider(request, include_returns)

    PROVIDER_VIEW_ORDERINGS = {"id", "name", "owner__name", "type__name"}

    @staticmethod
    def _csv(request, name):
        return [v for v in request.query_params.get(name, "").split(",") if v]

    def _list_by_provider(self, request, include_returns):
        # A page is a list of groups, each a provider view. A route with no ends at all (a
        # legacy route not yet migrated) is a group of its own, and a draft with only a
        # destination belongs to that destination's view, not to this list.
        shown = Q(provider__isnull=False) | Q(destination__isnull=True)
        matching = self.filter_queryset(self.get_queryset()).filter(shown)
        # Attributes of an integration the user cannot see never decide what is listed or
        # where: they are matched and sorted only on the integrations the user can see.
        visible = get_user_integrations_qs(user=request.user).values("pk")
        destination_types = self._csv(request, "destination_type__in")
        if destination_types:
            matching = matching.filter(
                Q(destination__in=visible, destination__type__value__in=destination_types)
                | Q(**UNTOUCHED_LEGACY, destinations__in=visible, destinations__type__value__in=destination_types)
            )
        if destination_types or {"destination_url", "destination_url__in"} & request.query_params.keys():
            matching = matching.filter(return_of_id__isnull=True)
        if not include_returns:
            matching = matching.filter(return_of_id__isnull=True)

        # A return belongs to the provider of the original it returns for.
        def with_group(queryset):
            return queryset.annotate(
                group_id=Case(
                    When(provider__isnull=True, then=F("id")),
                    When(return_of_id__isnull=False, then=F("destination_id")),
                    default=F("provider_id"),
                )
            )

        # The filters choose which providers are listed; a listed provider shows all its routes.
        matching_groups = with_group(self.get_queryset().filter(pk__in=matching.values("pk"))).values("group_id")
        rows = with_group(self.get_queryset().filter(shown))
        if not include_returns:
            rows = rows.filter(return_of_id__isnull=True)
        rows = rows.filter(group_id__in=matching_groups)
        providers = Integration.objects.filter(pk__in=rows.values("group_id"))
        unattached = rows.filter(provider__isnull=True).order_by("created_at", "id")
        if owner := request.query_params.get("owner"):
            try:
                owner_id = uuid.UUID(owner)
            except ValueError:
                raise drf_exceptions.ValidationError({"owner": "A valid organization id is required."})
            providers = providers.filter(pk__in=visible, owner_id=owner_id)
            unattached = unattached.filter(owner_id=owner_id)
        # Health and technology describe the provider; a route not yet migrated has none.
        provider_types = self._csv(request, "provider_type__in")
        if provider_types:
            providers = providers.filter(pk__in=visible, type__value__in=provider_types)
        statuses = self._csv(request, "status")
        if statuses:
            providers = providers.filter(pk__in=visible, status__status__in=statuses)
        if provider_types or statuses:
            unattached = unattached.none()
        ordering = request.query_params.get("ordering", "name")
        if ordering.lstrip("-") not in self.PROVIDER_VIEW_ORDERINGS:
            raise drf_exceptions.ValidationError(
                {"ordering": f"Use one of: {', '.join(sorted(self.PROVIDER_VIEW_ORDERINGS))}, with an optional leading '-'."}
            )
        field = ordering.lstrip("-")
        if field != "id":
            # a provider the user cannot see sorts first, by id, whatever its name is
            providers = providers.annotate(
                sort_key=Case(When(pk__in=visible, then=F(field)), default=Value(""), output_field=CharField())
            )
            field = "sort_key"
        providers = providers.order_by(f"-{field}" if ordering.startswith("-") else field, "id")
        groups = list(providers.values_list("pk", flat=True)) + list(unattached.values_list("pk", flat=True))
        paginator = ProviderViewsPagination()
        page = paginator.paginate_queryset(groups, request, view=self)
        order = {group_id: index for index, group_id in enumerate(page)}
        routes = sorted(
            rows.filter(group_id__in=order.keys()).select_related(
                "provider", "destination", "configuration",
                "provider__owner", "provider__type", "provider__status",
                "destination__owner", "destination__type", "destination__status",
            ),
            key=lambda r: (order[r.group_id], r.created_at, r.pk),
        )
        data = self.get_serializer(routes, many=True).data
        return paginator.get_paginated_response(data)

    def _list_around_integration(self, request):
        params = request.query_params
        try:
            start_id = uuid.UUID(str(params["integration_id"]))
        except ValueError:
            raise drf_exceptions.ValidationError({"integration_id": "A valid integration id is required."})
        hop = None
        if params.get("hop") not in (None, ""):
            if not params["hop"].isdigit() or int(params["hop"]) < 1:
                raise drf_exceptions.ValidationError({"hop": "Use a whole number of 1 or more."})
            hop = int(params["hop"])
        # Not visible and not existing look the same.
        generics.get_object_or_404(get_user_integrations_qs(user=request.user), pk=start_id)
        hop_of, arrows, truncated = neighborhood.get_neighborhood(start_id, hop)
        drafts = list(
            get_user_routes_qs(user=request.user).filter(
                Q(provider_id=start_id, destination__isnull=True)
                | Q(provider__isnull=True, destination_id=start_id)
            )
        )
        route_hop = {r.pk: 1 + min(hop_of[r.provider_id], hop_of[r.destination_id]) for r in arrows}
        route_hop.update({d.pk: 1 for d in drafts})
        annotated = {
            r.pk: r
            for r in self.get_queryset().filter(pk__in=[r.pk for r in arrows]).select_related(
                "provider", "destination", "configuration",
                "provider__owner", "provider__type", "provider__status",
                "destination__owner", "destination__type", "destination__status",
            )
        }
        # The return flag of routes the user cannot see still decides what `include_returns`
        # leaves out.
        is_return = dict(
            provider_views.with_return_of(Route.objects.filter(pk__in=[r.pk for r in arrows]))
            .values_list("pk", "return_of_id")
        )
        if not self._include_returns(request):
            arrows = [r for r in arrows if not is_return[r.pk]]
        draft_rows = {d.pk: d for d in self.get_queryset().filter(pk__in=[d.pk for d in drafts])}
        # One pass over the serializer, which also leaves out what the user cannot see.
        shown_rows = list(annotated.values()) + list(draft_rows.values())
        serialized = {
            row.pk: data for row, data in zip(shown_rows, self.get_serializer(shown_rows, many=True).data)
        }
        entries = []
        for route in sorted(arrows + drafts, key=lambda r: (route_hop[r.pk], r.created_at, r.pk)):
            shown = annotated.get(route.pk) or draft_rows.get(route.pk)
            if shown is None:
                entries.append({
                    "id": None,
                    "provider": {"id": str(route.provider_id)},
                    "destination": {"id": str(route.destination_id)},
                    "return_of": None,
                    "hop": route_hop[route.pk],
                })
                continue
            entry = dict(serialized[shown.pk])
            entry["hop"] = route_hop[route.pk]
            entries.append(entry)
        return Response({"results": entries, "truncated": truncated})

    def _group_provider_id(self):
        """The provider whose group a route belongs to: its own provider, or for a return
        route the provider of the original."""
        route = self.get_object()
        if not route.provider_id:
            raise drf_exceptions.ValidationError({"detail": "A route with no provider has no group."})
        original_id = provider_views.return_of(route)
        if original_id:
            return Route.objects.values_list("provider_id", flat=True).get(pk=original_id)
        return route.provider_id

    @action(detail=True, methods=["patch"], url_path="group/enabled", url_name="group-enabled")
    def switch_group(self, request, pk=None):
        """The group switch: write `enabled` on every route downstream of the provider."""
        enabled = request.data.get("enabled") if isinstance(request.data, dict) else None
        if not isinstance(enabled, bool):
            raise drf_exceptions.ValidationError({"enabled": "true or false is required."})
        provider_id = self._group_provider_id()
        changed, skipped = provider_views.set_group_enabled(provider_id, enabled, request.user)
        return Response({"changed": len(changed), "skipped": skipped, "route_ids": [str(pk) for pk in changed]})

    @action(detail=True, methods=["patch"], url_path="group/settings", url_name="group-settings")
    def edit_group_settings(self, request, pk=None):
        """Edit the provider's shared settings once and propagate them to its out-routes."""
        settings = request.data.get("settings") if isinstance(request.data, dict) else None
        if not isinstance(settings, dict):
            raise drf_exceptions.ValidationError({"settings": "An object is required."})
        rules = provider_views.RULE_KEYS & settings.keys()
        if rules:
            raise drf_exceptions.ValidationError(
                {"settings": f"{', '.join(sorted(rules))} is a rule of one route, not a shared setting."}
            )
        provider_id = self._group_provider_id()
        changed, skipped = provider_views.apply_shared_settings(provider_id, settings, request.user)
        return Response({"changed": changed, "skipped": skipped})

    @action(detail=True, methods=["delete"], url_path="configuration")
    def delete_configuration(self, request, pk: str | None = None) -> Response:
        """Detach this route's RouteConfiguration and hard-delete the row when
        no other route still references it. Matches the Django admin's delete
        intent without orphaning configurations shared across routes.
        """
        self._detach_route_configuration(self.get_object())
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def _detach_route_configuration(route: Route) -> None:
        # ``Route.configuration`` uses ``on_delete=SET_NULL``, so a concurrent
        # request attaching the same config between the existence check and
        # ``config.delete()`` could silently null that other route's FK. The
        # atomic block + row-level lock on the config narrows the window: any
        # concurrent transaction touching the same config must wait until ours
        # commits, so the "still referenced?" decision and the subsequent
        # delete observe a consistent snapshot.
        with transaction.atomic():
            config = route.configuration
            if config is None:
                return
            locked_config = type(config).objects.select_for_update().get(pk=config.pk)
            route.configuration = None
            route.save(update_fields=["configuration"])
            is_still_referenced = Route.objects.filter(configuration=locked_config).exists()
            if not is_still_referenced:
                locked_config.delete()

    def perform_create(self, serializer):
        # Same reason as perform_update: receivers may refuse the m2m write after the
        # Route row exists; without atomic() the refused create leaves an orphan Route.
        with transaction.atomic():
            serializer.save()

    def perform_update(self, serializer):
        # Receivers may refuse an m2m change (AmbiguousDefaultRouteError). ATOMIC_REQUESTS
        # is off, so without this the scalar fields would already be committed.
        with transaction.atomic():
            serializer.save()

    def handle_exception(self, exc):
        if isinstance(exc, AmbiguousDefaultRouteError):
            exc = v2_serializers.AmbiguousDefaultRouteConflict(exc)
        # Two requests creating the same pair pass validation together; the unique
        # constraint settles it.
        if isinstance(exc, IntegrityError) and "unique_route_provider_destination" in str(exc):
            exc = v2_serializers.RoutePairConflict()
        return super().handle_exception(exc)


class SingleOrBulkCreateModelMixin(mixins.CreateModelMixin):

    def create(self, request, *args, **kwargs):
        # We accept a single object or a list
        many = isinstance(request.data, list)
        serializer = self.get_serializer(data=request.data, many=many)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, headers=headers)


class TraceUpdateMixin:
    """
    Update Gundi Traces based on object id.
    """
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        # There may be multiple traces with the same object_id for multiple destinations
        traces = self.get_queryset().filter(object_id=kwargs['pk'])
        if traces.count() == 0:
            raise drf_exceptions.NotFound()
        serializer = self.get_serializer(traces, many=False,  data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)

    def perform_update(self, serializer):
        serializer.save()

    def partial_update(self, request, *args, **kwargs):
        kwargs['partial'] = True
        return self.update(request, *args, **kwargs)


class EventsView(
    SingleOrBulkCreateModelMixin,
    TraceUpdateMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint for sending Events (a.k.a Reports).
    """
    authentication_classes = []  # Authentication is handled by Keycloak
    permission_classes = []
    serializer_class = v2_serializers.EventCreateUpdateSerializer
    queryset = GundiTrace.objects.all()


class ObservationsView(
    SingleOrBulkCreateModelMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint for sending Observations (a.k.a Positions).
    """
    authentication_classes = []  # Authentication is handled by Keycloak
    permission_classes = []
    serializer_class = v2_serializers.ObservationCreateSerializer
    queryset = GundiTrace.objects.all()


class AttachmentViewSet(
    mixins.CreateModelMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint for managing event attachments
    """
    authentication_classes = []  # Authentication is handled by Keycloak
    permission_classes = []
    serializer_class = v2_serializers.EventAttachmentSerializer

    def get_queryset(self):
        return GundiTrace.objects.filter(
            object_type=StreamPrefixEnum.attachment.value,
            related_to=self.kwargs['event_pk']
        )

    def create(self, request, *args, **kwargs):
        if len(request.FILES) == 0:
            raise drf_exceptions.ValidationError("At least one file must be provided.")
        # We accept a single attachment or a list
        many = len(request.FILES) > 1
        for key in request.FILES.keys():
            request.data.pop(key)
        data = [
            {
                **request.data.dict(),
                "file": v
            }
            for k, v in request.FILES.items()
        ]
        context = self.get_serializer_context()
        if not many:
            data = data[0]
        serializer = self.get_serializer(data=data, many=many, context=context)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, headers=headers)


class MessagesView(
    SingleOrBulkCreateModelMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint for sending text messages
    """
    authentication_classes = []  # Authentication is handled by Keycloak
    permission_classes = []
    serializer_class = v2_serializers.TextMessageSerializer
    queryset = GundiTrace.objects.all()


class GundiTraceViewSet(
    mixins.ListModelMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint retrieving traces.
    """
    permission_classes = [permissions.IsSuperuser]
    filter_backends = [drf_filters.OrderingFilter, django_filters.rest_framework.DjangoFilterBackend]
    filterset_class = GundiTraceFilter
    ordering_fields = ['created_at', 'updated_at']
    ordering = ['-created_at']
    serializer_class = v2_serializers.GundiTraceRetrieveSerializer
    queryset = GundiTrace.objects.all()


class ActivityLogsViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet
):
    """
    An endpoint retrieving and revert activity logs.
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    filter_backends = [
        drf_filters.OrderingFilter,
        django_filters.rest_framework.DjangoFilterBackend,
        custom_filters.CustomizableSearchFilter
    ]
    filterset_class = ActivityLogFilter
    ordering_fields = ["created_at", ]
    ordering = ["-created_at"]
    search_fields = [  # Default search fields (used in the global search box)
        "title", "value", "created_by__username", "created_by__email",
        "integration__name", "integration__base_url", "integration__type__name", "integration__type__value",
    ]

    def get_queryset(self):
        queryset = ActivityLog.objects.all()
        if self.action == "list":
            queryset = queryset.defer("details")  # Exclude details field from the DB queries
        # Superusers can see all
        if self.request.user.is_superuser:
            return queryset
        # Returns a list with the logs of integrations that the user is allowed to see
        user_integrations = get_user_integrations_qs(user=self.request.user)
        return queryset.filter(integration__in=Subquery(user_integrations.values("id")))

    def get_serializer_class(self):
        if self.action == "list":
            return v2_serializers.ActivityLogBaseSerializer
        return v2_serializers.ActivityLogDetailsSerializer

    @action(detail=True, methods=["post", "put"])
    def revert(self, request, pk=None):
        activity_log = self.get_object()
        if not activity_log.is_reversible:
            raise drf_exceptions.ValidationError("This activity log is not reversible.")
        activity_log.revert()
        return Response({"status": "Activity reverted with success"})


class ActionTriggerView(
    viewsets.GenericViewSet
):
    """
    An endpoint for triggering actions
    """
    permission_classes = [permissions.IsSuperuser | permissions.IsOrgAdmin | permissions.IsOrgViewer]
    lookup_field = "value"
    serializer_class = v2_serializers.ActionTriggerSerializer

    @action(detail=True, methods=["post", "put"], lookup_field="value")
    def execute(self, request, integration_pk, value=None):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        integration = Integration.objects.get(id=integration_pk)
        integration_action = IntegrationAction.objects.get(integration_type=integration.type, value=value)
        response_data = integration_action.execute(
            integration=integration,
            run_in_background=serializer.data.get("run_in_background", False),
            config_overrides=serializer.data.get("config_overrides"),
            triggered_by=serializer.data.get("triggered_by", "manual"),
        )
        return Response(response_data, status=status.HTTP_200_OK)
