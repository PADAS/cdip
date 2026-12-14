import uuid
from django.db.models import Exists, OuterRef, Subquery
from django.utils.translation import gettext_lazy as _
import django_filters
from django_filters import rest_framework as django_filters_rest

from activity_log.models import ActivityLog
from core.permissions import IsGlobalAdmin, IsOrganizationMember
from integrations.models import (
    DeviceState,
    DeviceGroup,
    Device,
    Organization,
    InboundIntegrationType,
    InboundIntegrationConfiguration,
    OutboundIntegrationConfiguration,
    OutboundIntegrationType,
    BridgeIntegration,
    BridgeIntegrationType,
    Integration,
    IntegrationType,
    get_user_integrations_qs,
    Source, Route, GundiTrace, IntegrationAction, IntegrationStatus, ConnectionStatus, filter_connections_by_status
)
from core.widgets import CustomBooleanWidget, HasErrorBooleanWidget, OrphanedBooleanWidget, LenientModelChoiceFilter
from django.db.models import Q
from integrations.legacy_routes import live_legacy
from django.contrib.postgres.aggregates import ArrayAgg


# set the organization filter options to the organizations that user is member of
def organization_filter(request):
    qs = Organization.objects.order_by("name")
    if not IsGlobalAdmin.has_permission(None, request, None):
        return IsOrganizationMember.filter_queryset_for_user(qs, request.user, "name")
    return qs


# set the type filter options to the types relevant to the organizations that user is member of
def inbound_type_filter(request):
    type_qs = InboundIntegrationType.objects.all()
    if not IsGlobalAdmin.has_permission(None, request, None):
        org_qs = IsOrganizationMember.filter_queryset_for_user(
            Organization.objects.all(), request.user, "name"
        )
        types = Device.objects.filter(
            inbound_configuration__owner__in=org_qs
        ).values_list("inbound_configuration__type")
        type_qs = type_qs.filter(
            inboundintegrationconfiguration__type__in=types
        ).distinct()
    return type_qs


def outbound_integration_filter(request):
    qs = OutboundIntegrationConfiguration.objects.order_by("name")
    if not IsGlobalAdmin.has_permission(None, request, None):
        return IsOrganizationMember.filter_queryset_for_user(qs, request.user, "name")
    return qs


# set the type filter options to the types relevant to the organizations that user is member of
def outbound_type_filter(request):
    type_qs = OutboundIntegrationType.objects.all()
    if not IsGlobalAdmin.has_permission(None, request, None):
        org_qs = IsOrganizationMember.filter_queryset_for_user(
            Organization.objects.all(), request.user, "name"
        )
        type_qs = type_qs.filter(
            outboundintegrationconfiguration__owner__in=org_qs
        ).distinct()
    return type_qs


def bridge_type_filter(request):
    type_qs = BridgeIntegrationType.objects.all()
    if not IsGlobalAdmin.has_permission(None, request, None):
        org_qs = IsOrganizationMember.filter_queryset_for_user(
            Organization.objects.all(), request.user, "name"
        )
        type_qs = type_qs.filter(
            bridgeintegration__owner__in=org_qs
        ).distinct()
    return type_qs


class InboundIntegrationTypeFilter(django_filters.FilterSet):
    search = django_filters.CharFilter(
        method="filter_search", label=_("Name / Slug")
    )

    class Meta:
        model = InboundIntegrationType
        fields = ("search",)

    def filter_search(self, queryset, name, value):
        return queryset.filter(Q(name__icontains=value) | Q(slug__icontains=value))


class OutboundIntegrationTypeFilter(django_filters.FilterSet):
    search = django_filters.CharFilter(
        method="filter_search", label=_("Name / Slug")
    )

    class Meta:
        model = OutboundIntegrationType
        fields = ("search",)

    def filter_search(self, queryset, name, value):
        return queryset.filter(Q(name__icontains=value) | Q(slug__icontains=value))


class DeviceStateFilter(django_filters.FilterSet):

    external_id = django_filters.CharFilter(
        field_name="device__external_id",
        lookup_expr="icontains",
        label=_("External ID"),
    )

    organization = LenientModelChoiceFilter(
        queryset=organization_filter,
        field_name="device__inbound_configuration__owner",
        to_field_name="name",
        empty_label=_("Owners"),
    )

    inbound_config_type = LenientModelChoiceFilter(
        queryset=inbound_type_filter,
        field_name="device__inbound_configuration__type",
        to_field_name="name",
        empty_label=_("Types"),
    )

    class Meta:
        model = DeviceState
        fields = (
            "organization",
            "inbound_config_type",
            "external_id",
        )

    @property
    def qs(self):
        qs = super().qs
        if not IsGlobalAdmin.has_permission(None, self.request, None):
            return IsOrganizationMember.filter_queryset_for_user(
                qs, self.request.user, "device__inbound_configuration__owner__name"
            )
        else:
            return qs


class DeviceGroupFilter(django_filters.FilterSet):

    device_group = django_filters.CharFilter(
        field_name="name", lookup_expr="icontains", label="Name"
    )

    organization = LenientModelChoiceFilter(
        queryset=organization_filter,
        field_name="owner",
        to_field_name="name",
        empty_label=_("All Organizations"),
    )

    destinations = LenientModelChoiceFilter(
        queryset=outbound_integration_filter,
        field_name="destinations",
        to_field_name="name",
        empty_label=_("All Destinations"),
    )

    orphaned = django_filters.BooleanFilter(
        method="filter_orphaned",
        label="Orphaned only",
        widget=OrphanedBooleanWidget,
    )

    class Meta:
        model = DeviceGroup
        fields = ("organization", "device_group", "destinations", "orphaned")

    def filter_orphaned(self, qs, name, value):
        if value:
            return qs.filter(
                inbound_integration_configurations__isnull=True,
                destinations__isnull=True,
            ).distinct()
        return qs

    def __init__(self, *args, **kwargs):
        # this can appropriately update the ui filter elements
        # check for stored values and set form values accordingly
        super(DeviceGroupFilter, self).__init__(*args, **kwargs)
        if "owner_filter" in self.request.session:
            self.form.initial["organization"] = self.request.session["owner_filter"]

    @property
    def qs(self):
        qs = super().qs
        if "organization" in self.data:
            if not self.data.get("organization"):
                self.request.session.pop("owner_filter", None)
            else:
                self.request.session["owner_filter"] = self.data["organization"]
        if not IsGlobalAdmin.has_permission(None, self.request, None):
            return IsOrganizationMember.filter_queryset_for_user(
                qs, self.request.user, "owner__name"
            )
        if "owner_filter" in self.request.session:
            return qs.filter(owner__name=self.request.session["owner_filter"])
        return qs


class DeviceFilter(django_filters.FilterSet):

    external_id = django_filters.CharFilter(
        field_name="external_id", lookup_expr="icontains", label=_("External ID")
    )

    organization = LenientModelChoiceFilter(
        queryset=organization_filter,
        field_name="inbound_configuration__owner",
        to_field_name="name",
        empty_label=_("Owners"),
    )

    inbound_config_type = LenientModelChoiceFilter(
        queryset=inbound_type_filter,
        field_name="inbound_configuration__type",
        to_field_name="name",
        empty_label=_("Types"),
    )

    class Meta:
        model = Device
        fields = (
            "organization",
            "inbound_config_type",
            "external_id",
        )

    def __init__(self, *args, **kwargs):
        # this can appropriately update the ui filter elements
        # check for stored values and set form values accordingly
        super(DeviceFilter, self).__init__(*args, **kwargs)
        if "owner_filter" in self.request.session:
            self.form.initial["organization"] = self.request.session["owner_filter"]

    @property
    def qs(self):
        qs = super().qs
        if "organization" in self.data:
            if not self.data.get("organization"):
                self.request.session.pop("owner_filter", None)
            else:
                self.request.session["owner_filter"] = self.data["organization"]
        if not IsGlobalAdmin.has_permission(None, self.request, None):
            return IsOrganizationMember.filter_queryset_for_user(
                qs, self.request.user, "owner__name"
            )
        if "owner_filter" in self.request.session:
            return qs.filter(
                inbound_configuration__owner__name=self.request.session["owner_filter"]
            )
        return qs


def filter_has_error_key(queryset, name, value):
    fn = queryset.filter if value else queryset.exclude
    return fn(state__has_key='error')


class InboundIntegrationFilter(django_filters.FilterSet):

    name = django_filters.CharFilter(
        field_name="name", lookup_expr="icontains", label=_("Name")
    )

    organization = LenientModelChoiceFilter(
        queryset=organization_filter,
        field_name="owner",
        to_field_name="name",
        empty_label=_("All Owners"),
    )

    inbound_config_type = LenientModelChoiceFilter(
        queryset=inbound_type_filter,
        field_name="type",
        to_field_name="name",
        empty_label=_("All Types"),
    )

    enabled = django_filters.BooleanFilter(widget=CustomBooleanWidget)

    has_errors =  django_filters.BooleanFilter(widget=HasErrorBooleanWidget,
        field_name='state',
        method=filter_has_error_key
       )

    class Meta:
        model = InboundIntegrationConfiguration
        fields = ("name", "organization", "inbound_config_type", "enabled")

    def __init__(self, *args, **kwargs):
        # this can appropriately update the ui filter elements
        # check for stored values and set form values accordingly
        super(InboundIntegrationFilter, self).__init__(*args, **kwargs)
        if "owner_filter" in self.request.session:
            self.form.initial["organization"] = self.request.session["owner_filter"]

    @property
    def qs(self):
        qs = super().qs
        if "organization" in self.data:
            if not self.data.get("organization"):
                self.request.session.pop("owner_filter", None)
            else:
                self.request.session["owner_filter"] = self.data["organization"]
        if not IsGlobalAdmin.has_permission(None, self.request, None):
            return IsOrganizationMember.filter_queryset_for_user(
                qs, self.request.user, "owner__name"
            )
        if "owner_filter" in self.request.session:
            return qs.filter(owner__name=self.request.session["owner_filter"])
        return qs


class OutboundIntegrationFilter(django_filters.FilterSet):
    def affected_destinations_filter(self, request, name, value):
        return OutboundIntegrationConfiguration.objects.filter(
            Q(devicegroup__inbound_integration_configurations__type__name__icontains=value) |
            Q(devicegroup__devices__inbound_configuration__type__name__icontains=value)).order_by('id').distinct('id')

    name = django_filters.CharFilter(
        field_name="name", lookup_expr="icontains", label=_("Name")
    )

    organization = LenientModelChoiceFilter(
        queryset=organization_filter,
        field_name="owner",
        to_field_name="name",
        empty_label=_("All Owners"),
    )

    outbound_config_type = LenientModelChoiceFilter(
        queryset=outbound_type_filter,
        field_name="type",
        to_field_name="name",
        empty_label=_("All Outbound Types"),
    )

    enabled = django_filters.BooleanFilter(widget=CustomBooleanWidget)

    has_errors = django_filters.BooleanFilter(
        widget=HasErrorBooleanWidget,
        field_name='state',
        method=filter_has_error_key,
    )

    outbound_affected_destinations = LenientModelChoiceFilter(
        queryset=inbound_type_filter,
        method='affected_destinations_filter',
        to_field_name="name",
        empty_label=_("All Inbound Integration Types"),
        field_name="name",
    )

    class Meta:
        model = OutboundIntegrationConfiguration
        fields = ("name", "organization", "outbound_config_type", "outbound_affected_destinations", "enabled")

    def __init__(self, *args, **kwargs):
        # this can appropriately update the ui filter elements
        # check for stored values and set form values accordingly
        super(OutboundIntegrationFilter, self).__init__(*args, **kwargs)
        if "owner_filter" in self.request.session:
            self.form.initial["organization"] = self.request.session["owner_filter"]

    @property
    def qs(self):
        qs = super().qs
        if "organization" in self.data:
            if not self.data.get("organization"):
                self.request.session.pop("owner_filter", None)
            else:
                self.request.session["owner_filter"] = self.data["organization"]

        # if "outbound_affected_destinations" in self.data:
        #     # get all device groups associated with the selected inbound type
        #     selected_inbound_type = self.data["outbound_affected_destinations"]
        #     associated_device_groups = InboundIntegrationConfiguration.objects.filter_by(selected_inbound_type)
        #     # get all destination(s) associated with the device groups
        #     self.data["outbound_affected_destinations"] = associated_device_groups

        if not IsGlobalAdmin.has_permission(None, self.request, None):
            return IsOrganizationMember.filter_queryset_for_user(
                qs, self.request.user, "owner__name"
            )
        if "owner_filter" in self.request.session:
            return qs.filter(owner__name=self.request.session["owner_filter"])
        return qs


class BridgeIntegrationFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(
        field_name="name", lookup_expr="icontains", label=_("Name")
    )

    organization = LenientModelChoiceFilter(
        queryset=organization_filter,
        field_name="owner",
        to_field_name="name",
        empty_label=_("All Owners"),
    )

    bridge_type = LenientModelChoiceFilter(
        queryset=bridge_type_filter,
        field_name="type",
        to_field_name="name",
        empty_label=_("All Types"),
    )

    enabled = django_filters.BooleanFilter(widget=CustomBooleanWidget)

    has_errors = django_filters.BooleanFilter(
        widget=HasErrorBooleanWidget,
        field_name='state',
        method=filter_has_error_key,
    )

    class Meta:
        model = BridgeIntegration
        fields = ("name", "organization", "bridge_type", "enabled")

    def __init__(self, *args, **kwargs):
        super(BridgeIntegrationFilter, self).__init__(*args, **kwargs)
        if "owner_filter" in self.request.session:
            self.form.initial["organization"] = self.request.session["owner_filter"]

    @property
    def qs(self):
        qs = super().qs
        if "organization" in self.data:
            if not self.data.get("organization"):
                self.request.session.pop("owner_filter", None)
            else:
                self.request.session["owner_filter"] = self.data["organization"]
        if not IsGlobalAdmin.has_permission(None, self.request, None):
            return IsOrganizationMember.filter_queryset_for_user(
                qs, self.request.user, "owner__name"
            )
        if "owner_filter" in self.request.session:
            return qs.filter(owner__name=self.request.session["owner_filter"])
        return qs


class CharInFilter(django_filters_rest.BaseInFilter, django_filters_rest.CharFilter):
    pass


class IntegrationFilter(django_filters_rest.FilterSet):
    action_type = django_filters_rest.CharFilter(field_name="type__actions__type", lookup_expr="iexact", distinct=True)
    action_type__in = CharInFilter(field_name="type__actions__type", lookup_expr="in", distinct=True)
    action = django_filters_rest.CharFilter(field_name="type__actions__value", lookup_expr="iexact", )
    action__in = CharInFilter(field_name="type__actions__value", lookup_expr="in", )
    status = django_filters_rest.CharFilter(field_name="status__status", lookup_expr="iexact", )
    status__in = CharInFilter(field_name="status__status", lookup_expr="in", )
    is_used_as_provider = django_filters_rest.BooleanFilter(method="filter_is_used_as_provider")

    class Meta:
        model = Integration
        fields = {
            'id': ['exact', 'in'],
            'base_url': ['exact', 'iexact', 'in'],
            'enabled': ['exact', 'in'],
            'type': ['exact', 'in'],
            'owner': ['exact', 'in'],
        }

    def filter_is_used_as_provider(self, queryset, name, value):
        # Get integrations set as provider in any route
        # Exists, not a Q: negated, a Q on a multi-valued relation stops describing one row
        used = live_legacy("routing_rules_by_provider") | Exists(
            Route.objects.filter(provider_id=OuterRef("pk"), destination__isnull=False)
        )
        return queryset.filter(used if value else ~used).distinct()


# The M2M rows of a migrated arrow stay for rollback, so they only count on a route that has
# not been touched: no end of its own and no legacy_route_id.
UNTOUCHED_LEGACY = {"provider__isnull": True, "destination__isnull": True, "legacy_route_id__isnull": True}


class ConnectionFilter(django_filters_rest.FilterSet):
    provider_type = django_filters_rest.CharFilter(field_name="type__value", lookup_expr="iexact")
    provider_type__in = CharInFilter(field_name="type__value", lookup_expr="in")
    destination_type = django_filters_rest.CharFilter(method='filter_by_destination_type')
    destination_type__in = CharInFilter(method='filter_by_destination_type', lookup_expr="in")
    destination_url = django_filters_rest.CharFilter(method='filter_by_destination_url')
    destination_url__in = CharInFilter(method='filter_by_destination_url', lookup_expr="in")
    destination_id = django_filters_rest.UUIDFilter(method='filter_by_destination_id')
    source_id = django_filters_rest.UUIDFilter(method='filter_by_source_id')
    status = django_filters_rest.CharFilter(method='filter_by_status')

    class Meta:
        model = Integration
        fields = {
            'owner': ['exact', 'in'],
        }

    def filter_by_destination_type(self, queryset, name, value):
        destinations = value if isinstance(value, list) else [value]
        # Integrations having at least one destination with a type matching at least one of the provided values
        return queryset.filter(
            live_legacy("routing_rules_by_provider", destinations__type__value__in=destinations)
            | Q(routes_out__destination__type__value__in=destinations)
        ).distinct()

    def filter_by_destination_url(self, queryset, name, value):
        destination_urls = value if isinstance(value, list) else [value]
        # Integrations having at least one destination with an url matching at least one of the provided values
        return queryset.filter(
            live_legacy("routing_rules_by_provider", destinations__base_url__in=destination_urls)
            | Q(routes_out__destination__base_url__in=destination_urls)
        ).distinct()

    def filter_by_destination_id(self, queryset, name, value):
        # Filter integrations having a destination with id matching the provided value
        return queryset.filter(
            live_legacy("routing_rules_by_provider", destinations__id=str(value))
            | Q(routes_out__destination_id=str(value))
        ).distinct()

    def filter_by_source_id(self, queryset, name, value):
        # Filter integrations having at source with id matching the provided value
        return queryset.filter(
            sources_by_integration__id=str(value)
        )

    def filter_by_status(self, queryset, name, value):
        return filter_connections_by_status(queryset=queryset, status=value)


class IntegrationTypeFilter(django_filters_rest.FilterSet):
    action_type = django_filters_rest.CharFilter(field_name="actions__type", lookup_expr="iexact", distinct=True)
    action_type__in = CharInFilter(field_name="actions__type", lookup_expr="in", distinct=True)
    action = django_filters_rest.CharFilter(field_name="actions__value", lookup_expr="iexact", )
    action__in = CharInFilter(field_name="actions__value", lookup_expr="in", )
    in_use_only = django_filters_rest.BooleanFilter(method='filter_types_in_use_only')
    has_webhook = django_filters_rest.BooleanFilter(method="filter_types_with_webhook")
    is_provider = django_filters_rest.BooleanFilter(method="filter_types_is_provider")

    class Meta:
        model = IntegrationType
        fields = {
            'value': ['exact', 'iexact', 'in'],
        }

    def filter_types_in_use_only(self, queryset, name, value):
        if value:  # in_use_only = True
            # Get only the types under use in integrations related to the current user
            user_integrations = get_user_integrations_qs(user=self.request.user)
            return queryset.filter(
                id__in=Subquery(user_integrations.values("type").distinct())
            )
        return queryset

    def filter_types_with_webhook(self, queryset, name, value):
        return queryset.filter(~Q(webhook__isnull=value))

    def filter_types_is_provider(self, queryset, name, value):
        # Types having pull actions or webhooks can be data providers
        is_provider_q = Q(actions__type=IntegrationAction.ActionTypes.PULL_DATA.value) | Q(webhook__isnull=False)
        if value:
            return queryset.filter(is_provider_q)
        else:
            return queryset.filter(~is_provider_q)


class SourceFilter(django_filters_rest.FilterSet):
    provider = django_filters_rest.CharFilter(field_name="integration__id", lookup_expr="iexact")
    provider_type = django_filters_rest.CharFilter(field_name="integration__type__value", lookup_expr="iexact")
    provider_type__in = CharInFilter(field_name="integration__type__value", lookup_expr="in")
    destination_type = django_filters_rest.CharFilter(method='filter_by_destination_type')
    destination_type__in = CharInFilter(method='filter_by_destination_type', lookup_expr="in")
    destination_url = django_filters_rest.CharFilter(method='filter_by_destination_url')
    destination_url__in = CharInFilter(method='filter_by_destination_url', lookup_expr="in")
    owner = django_filters_rest.CharFilter(field_name="integration__owner__id", lookup_expr="iexact")
    owner__in = CharInFilter(field_name="integration__owner__id", lookup_expr="in")

    class Meta:
        model = Source
        fields = {
            'external_id': ['exact', 'iexact', 'in'],
        }

    def filter_by_destination_type(self, queryset, name, value):
        destinations = value if isinstance(value, list) else [value]
        # Annotate the destination types
        qs_with_destination_types = queryset.annotate(
            destination_types=ArrayAgg(
                "integration__routing_rules_by_provider__destinations__type__value",
                filter=live_legacy("integration__routing_rules_by_provider", destinations__isnull=False),
                distinct=True,
            ),
            arrow_destination_types=ArrayAgg(
                "integration__routes_out__destination__type__value",
                filter=Q(integration__routes_out__destination__isnull=False),
                distinct=True,
            ),
        )
        # Filter integrations having at least one destination with a match, through a legacy route or an arrow
        return qs_with_destination_types.filter(
            Q(destination_types__overlap=destinations) | Q(arrow_destination_types__overlap=destinations)
        )

    def filter_by_destination_url(self, queryset, name, value):
        destination_urls = value if isinstance(value, list) else [value]
        # Annotate the destination urls
        qs_with_destination_urls = queryset.annotate(
            destination_urls=ArrayAgg(
                "integration__routing_rules_by_provider__destinations__base_url",
                filter=live_legacy("integration__routing_rules_by_provider", destinations__isnull=False),
                distinct=True,
            ),
            arrow_destination_urls=ArrayAgg(
                "integration__routes_out__destination__base_url",
                filter=Q(integration__routes_out__destination__isnull=False),
                distinct=True,
            ),
        )
        # Filter integrations having at least one destination with a match, through a legacy route or an arrow
        return qs_with_destination_urls.filter(
            Q(destination_urls__overlap=destination_urls) | Q(arrow_destination_urls__overlap=destination_urls)
        )


class RouteFilter(django_filters_rest.FilterSet):
    provider = django_filters_rest.CharFilter(method="filter_by_provider")
    provider__in = CharInFilter(method="filter_by_provider", lookup_expr="in")
    destination = django_filters_rest.CharFilter(method="filter_by_destination")
    destination__in = CharInFilter(method="filter_by_destination", lookup_expr="in")
    destination_url = django_filters_rest.CharFilter(
        method='filter_by_destination_url'
    )
    destination_url__in = CharInFilter(
        method='filter_by_destination_url',
        lookup_expr="in"
    )

    class Meta:
        model = Route
        fields = {
            'id': ['exact', 'iexact', 'in'],
        }

    # Arrows and drafts carry the integration in a FK; legacy routes only in the M2M.
    @staticmethod
    def _as_list(value):
        return value if isinstance(value, list) else [value]

    @classmethod
    def _uuids(cls, value):
        ids = []
        for item in cls._as_list(value):
            try:
                ids.append(uuid.UUID(str(item)))
            except ValueError:
                continue
        return ids

    def filter_by_provider(self, queryset, name, value):
        ids = self._uuids(value)
        return queryset.filter(
            Q(provider__id__in=ids) | Q(**UNTOUCHED_LEGACY, data_providers__id__in=ids)
        ).distinct()

    def filter_by_destination(self, queryset, name, value):
        ids = self._uuids(value)
        return queryset.filter(
            Q(destination__id__in=ids) | Q(**UNTOUCHED_LEGACY, destinations__id__in=ids)
        ).distinct()

    def filter_by_destination_url(self, queryset, name, value):
        urls = self._as_list(value)
        # a destination the user cannot see never matches by its url
        visible = get_user_integrations_qs(self.request.user).values("pk")
        return queryset.filter(
            Q(destination__in=visible, destination__base_url__in=urls)
            | Q(**UNTOUCHED_LEGACY, destinations__in=visible, destinations__base_url__in=urls)
        ).distinct()


class GundiTraceFilter(django_filters_rest.FilterSet):

    class Meta:
        model = GundiTrace
        fields = {
            'object_id': ['exact', ],
            'related_to': ['exact', ],
            'data_provider': ['exact', ],
            'destination': ['exact', ],
            'external_id': ['exact', ],
            'discarded_at': ['isnull', ],
        }


class ActivityLogFilter(django_filters_rest.FilterSet):
    log_level = django_filters_rest.CharFilter(method='filter_by_log_level')
    log_type = django_filters_rest.CharFilter(
        field_name="log_type",
        lookup_expr="exact",
    )
    origin = django_filters_rest.CharFilter(
        field_name="origin",
        lookup_expr="exact",
    )
    integration = django_filters_rest.CharFilter(
        field_name="integration__id",
        lookup_expr="exact",
    )
    integration__in = CharInFilter(
        field_name="integration__id",
        lookup_expr="in",
    )
    integration_type = django_filters_rest.CharFilter(method="filter_by_integration_type")
    value = django_filters_rest.CharFilter(
        field_name="value",
        lookup_expr="exact",
    )
    from_date = django_filters_rest.DateTimeFilter(field_name="created_at", lookup_expr="gte")
    to_date = django_filters_rest.DateTimeFilter(field_name="created_at", lookup_expr="lte")
    is_reversible = django_filters_rest.BooleanFilter(field_name="is_reversible")

    class Meta:
        model = ActivityLog
        exclude = ["title", "details", "revert_data", ]

    def filter_by_log_level(self, queryset, name, value):
        return queryset.filter(log_level__gte=int(value))

    def filter_by_integration_type(self, queryset, name, value):
        # Materialize the ids instead of passing a Subquery: behind an opaque
        # subquery the planner gets a type-blind row estimate and picks a
        # newest-first created_at walk for every slug — unbounded for quiet
        # types and non-terminating for unknown slugs (which are user
        # supplied). With literal ids it has real per-id statistics and uses
        # the (integration, -created_at) composite index where it matters.
        # See docs/superpowers/runbooks/2026-07-10-gundi-5409-explain-validation.md.
        integrations = Integration.objects.filter(type__value__iexact=value)
        request = getattr(self, "request", None)
        user = getattr(request, "user", None)
        if user is not None and not user.is_superuser:
            # Mirror the viewset's org scoping (get_user_integrations_qs) so
            # the id list stays small and a type owned entirely by other orgs
            # short-circuits here. Scoping-wise this is redundant with the
            # viewset (which already prevents leakage) - it only prunes ids.
            integrations = integrations.filter(
                id__in=Subquery(get_user_integrations_qs(user=user).values("id"))
            )
        integration_ids = list(integrations.values_list("id", flat=True))
        if not integration_ids:
            # Unknown/typo'd slug, or no integrations of this type visible to
            # this user: empty result, no query against the partitioned table
            return queryset.none()
        return queryset.filter(integration__in=integration_ids)
