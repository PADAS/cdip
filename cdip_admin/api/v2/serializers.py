import re
import uuid
from datetime import datetime
from typing import Any, Iterable

import jsonschema
from rest_framework import serializers, status
from rest_framework import exceptions as drf_exceptions
from core.enums import RoleChoices
from accounts.utils import add_or_create_user_in_org
from accounts.models import AccountProfileOrganization, AccountProfile, UserAgreement, EULA
from core.utils import timezone_from_offset, parse_crontab_schedule_from_dict
from integrations.models import IntegrationConfiguration, IntegrationType, IntegrationAction, Integration, Route, \
    Source, SourceState, SourceConfiguration, SourceFilter, ensure_default_route, RouteConfiguration, \
    get_user_integrations_qs, \
    GundiTrace, WebhookConfiguration, IntegrationWebhook, IntegrationStatus, ConnectionStatus, \
    AmbiguousDefaultRouteError
from integrations import provider_views
from integrations.filters import UNTOUCHED_LEGACY
from integrations.utils import register_integration_type_in_kong
from organizations.models import Organization
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django.db import IntegrityError, transaction
from django.core import exceptions as django_exceptions
from django_celery_beat.models import CrontabSchedule
from gundi_core.schemas.v2 import EventPriority, StreamPrefixEnum
from .utils import send_events_to_routing, send_attachments_to_routing, send_observations_to_routing, \
    send_event_update_to_routing, send_text_messages_to_routing

User = get_user_model()

# The external_id ingestion assigns when a client submits without a source. It is a
# real Source row, so a whitelist that omits it silently drops every sourceless
# submission from that provider.
DEFAULT_SOURCE_EXTERNAL_ID = "default-source"


class DuplicateIntegrationError(drf_exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "conflict"


class DuplicateSourceError(drf_exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "conflict"


class DuplicateSourceFilterError(drf_exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "conflict"


class AmbiguousDefaultRouteConflict(drf_exceptions.APIException):
    """409 for a route change that would leave a provider without a clear default
    route (spec §5.1). Body: {"detail": ..., "candidates": [{"id", "name"}]}."""
    status_code = status.HTTP_409_CONFLICT
    default_code = "ambiguous_default_route"

    def __init__(self, error: AmbiguousDefaultRouteError):
        super().__init__(detail={
            "detail": str(error),
            "candidates": [{"id": str(route.pk), "name": route.name} for route in error.candidates],
        })


class UserWorkspaceSerializer(serializers.ModelSerializer):
    """One workspace a user belongs to.

    ``id`` is the membership id (``AccountProfileOrganization.id``) and is
    what future membership-scoped actions (e.g. leave-workspace) target.
    ``workspace_id`` is the organization id and is what the frontend uses
    to link to the workspace itself.
    """

    name = serializers.CharField(source="organization.name")
    workspace_id = serializers.UUIDField(source="organization.id")
    role = serializers.CharField()

    class Meta:
        model = AccountProfileOrganization
        fields = ("id", "workspace_id", "name", "role")


class UserDetailsRetrieveSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    accepted_eula = serializers.SerializerMethodField()
    contact_email = serializers.SerializerMethodField()
    workspaces = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "full_name",
            "is_superuser",
            "accepted_eula",
            "contact_email",
            "workspaces",
        )

    def get_full_name(self, obj):
        return f"{obj.first_name} {obj.last_name}".strip().capitalize()

    def get_accepted_eula(self, obj):
        try:
            agreement = UserAgreement.objects.get(user=obj, eula=EULA.objects.get_active_eula())
        except UserAgreement.DoesNotExist as e:
            return False
        else:
            return agreement.accept

    def get_contact_email(self, obj):
        profile = getattr(obj, "accountprofile", None)
        return profile.contact_email if profile else None

    def get_workspaces(self, obj):
        profile = getattr(obj, "accountprofile", None)
        if not profile:
            return []
        memberships = (
            profile.accountprofileorganization_set
            .select_related("organization")
            .all()
        )
        return UserWorkspaceSerializer(memberships, many=True).data


class UserDetailsUpdateSerializer(serializers.Serializer):
    """PATCH /v2/users/me/ — splits writes between User (first/last name)
    and AccountProfile (contact_email), atomically. Response uses the
    retrieve serializer shape so the frontend can refresh from one call.
    """

    USER_FIELDS = ("first_name", "last_name")

    first_name = serializers.CharField(required=False, max_length=150, allow_blank=True)
    last_name = serializers.CharField(required=False, max_length=150, allow_blank=True)
    contact_email = serializers.EmailField(required=False, allow_null=True)

    def update(self, instance, validated_data):
        with transaction.atomic():
            user_fields = {
                k: v for k, v in validated_data.items() if k in self.USER_FIELDS
            }
            if user_fields:
                for k, v in user_fields.items():
                    setattr(instance, k, v)
                instance.save(update_fields=list(user_fields.keys()))

            if "contact_email" in validated_data:
                profile, _ = AccountProfile.objects.get_or_create(user=instance)
                profile.contact_email = validated_data["contact_email"]
                profile.save(update_fields=["contact_email"])

        return instance

    def to_representation(self, instance):
        return UserDetailsRetrieveSerializer(instance, context=self.context).data


class OrganizationSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()

    class Meta:
        model = Organization
        fields = ["id", "name", "description", "role"]
        ref_name = "OrganizationV2"

    def get_role(self, obj):
        user = self.context.get("request").user
        if user.is_superuser:
            return "superuser"
        return obj.accountprofileorganization_set.filter(accountprofile__user=user).last().role


class InviteUserSerializer(serializers.Serializer):
    """
    Custom Serializer to support inviting users to an organization
    """

    email = serializers.EmailField(max_length=200, required=True)
    role = serializers.ChoiceField(choices=[(tag.value, tag.value) for tag in RoleChoices])
    first_name = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    last_name = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")

    class Meta:
        fields = (
            "email",
            "role",
            "first_name",
            "last_name"

        )

    def create(self, validated_data):
        org_id = self.context.get("view", {}).kwargs.get("organization_pk")
        role = validated_data.pop("role")
        return add_or_create_user_in_org(org_id=org_id, role=role, user_data=validated_data)

    def update(self, instance, validated_data):
        pass

    def validate_email(self, value):
        """
        Check if the user is already part of the Organization
        """
        email_clean = value.strip().lower()
        try:
            user = User.objects.get(Q(username=email_clean) | Q(email=email_clean))
        except User.DoesNotExist:
            pass  # New user
        else:  # Existent user
            org_id = self.context.get("view", {}).kwargs.get("pk")
            try:  # Check if user belongs to the organization
                is_organization_member = user.accountprofile.organizations.filter(id=org_id).exists()
            except AccountProfile.DoesNotExist:
                is_organization_member = False  # Superusers or other users created through the django admin

            if is_organization_member:
                raise drf_exceptions.ValidationError("The user is already a member of this organization.")

        return email_clean


class OrganizationMemberRetrieveSerializer(serializers.ModelSerializer):
    first_name = serializers.SerializerMethodField()
    last_name = serializers.SerializerMethodField()
    full_name = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()
    role = serializers.SerializerMethodField()

    class Meta:
        model = AccountProfileOrganization
        fields = (
            "id",
            "first_name",
            "last_name",
            "full_name",
            "email",
            "role",
        )

    def get_first_name(self, obj):
        return obj.accountprofile.user.first_name

    def get_last_name(self, obj):
        return obj.accountprofile.user.last_name

    def get_full_name(self, obj):
        return f"{self.get_first_name(obj)} {self.get_last_name(obj)}"

    def get_email(self, obj):
        return obj.accountprofile.user.email or obj.accountprofile.user.username

    def get_role(self, obj):
        return obj.role


class RemoveMemberSerializer(serializers.Serializer):
    """ Custom Serializer to support bulk removal of members from an organization"""

    member_ids = serializers.ListField(write_only=True, required=True)
    # ToDo: Validate ids?

    def create(self, validated_data):
        pass

    def update(self, instance, validated_data):
        pass


class OrganizationMemberUpdateSerializer(serializers.Serializer):
    role = serializers.CharField(required=False)
    first_name = serializers.CharField(required=False)
    last_name = serializers.CharField(required=False)

    def create(self, validated_data):
        pass

    def update(self, instance, validated_data):
        if "role" in validated_data:
            instance.role = validated_data.pop("role")
            instance.save()
        # The rest of the data goes to the user model
        user = instance.accountprofile.user
        for k, v in validated_data.items():
            setattr(user, k, v)
        user.save()
        return instance


class IntegrationTypeSummarySerializer(serializers.ModelSerializer):

    class Meta:
        model = IntegrationType
        fields = ["id", "name", "value", "help_center_url", ]


class OwnerSummarySerializer(serializers.ModelSerializer):

    class Meta:
        model = Organization
        fields = ["id", "name", ]


class OwnerSerializer(serializers.ModelSerializer):

    class Meta:
        model = Organization
        fields = ["id", "name", "description"]


class IntegrationActionSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = IntegrationAction
        fields = (
            "id",
            "type",
            "name",
            "value"
        )


class IntegrationActionFullSerializer(serializers.ModelSerializer):
    class Meta:
        model = IntegrationAction
        fields = (
            "id",
            "type",
            "name",
            "value",
            "description",
            "schema",
            "ui_schema"
        )


class IntegrationWebhookSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = IntegrationAction
        fields = (
            "id",
            "name",
            "value"
        )


class IntegrationWebhookFullSerializer(serializers.ModelSerializer):
    class Meta:
        model = IntegrationWebhook
        fields = (
            "id",
            "name",
            "value",
            "description",
            "schema",
            "ui_schema",
        )


# Integration slug charset, shared by the API and gundi-core's schemas
# (IntegrationType/Action/Webhook `.value` all use regex="^[a-z0-9_]+$").
# Enforced here so the API rejects slugs the client cannot parse, rather than
# silently storing them via update_or_create (which bypasses the model
# SlugField validators).
SLUG_VALUE_REGEX = re.compile(r"[a-z0-9_]+")


def validate_slug_value(value):
    # fullmatch, not match: `match` against a `...$` pattern would accept a
    # trailing newline (e.g. "tech_x\n"), since Python's `$` matches just before
    # a final \n. fullmatch requires the ENTIRE string to be the slug.
    if not SLUG_VALUE_REGEX.fullmatch(value or ""):
        raise serializers.ValidationError(
            "Must contain only lowercase letters, digits, and underscores "
            "(matching ^[a-z0-9_]+$)."
        )
    return value


class IntegrationWebhookCreateUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = IntegrationWebhook
        fields = (
            "name",
            "value",
            "description",
            "schema",
            "ui_schema",
        )

    def validate_value(self, value):
        return validate_slug_value(value)


class IntegrationActionCreateUpdateSerializer(serializers.ModelSerializer):
    crontab_schedule = serializers.JSONField(write_only=True, required=False)

    class Meta:
        model = IntegrationAction
        fields = (
            "type",
            "name",
            "value",
            "description",
            "schema",
            "ui_schema",
            "is_periodic_action",
            "crontab_schedule"
        )

    def validate_value(self, value):
        return validate_slug_value(value)


class IntegrationTypeFullSerializer(serializers.ModelSerializer):
    actions = IntegrationActionFullSerializer(many=True, read_only=True)
    webhook = IntegrationWebhookFullSerializer(read_only=True)

    class Meta:
        model = IntegrationType
        fields = (
            "id",
            "name",
            "value",
            "description",
            "actions",
            "webhook",
            "help_center_url",
        )


class IntegrationTypeIdempotentCreateSerializer(serializers.ModelSerializer):
    actions = IntegrationActionCreateUpdateSerializer(many=True, write_only=True)
    webhook = IntegrationWebhookCreateUpdateSerializer(required=False, write_only=True)
    value = serializers.CharField(required=True)
    register_webhook_in_kong = serializers.BooleanField(write_only=True, default=True)

    class Meta:
        model = IntegrationType
        fields = (
            "name",
            "value",
            "description",
            "actions",
            "webhook",
            "register_webhook_in_kong",
            "service_url",
        )

    def validate_value(self, value):
        # Skip uniqueness validation for idempotent creation, but enforce the
        # slug charset (matches gundi-core's IntegrationType.value regex).
        return validate_slug_value(value)

    def validate(self, data):
        """
        Validate the actions or webhook data
        """
        for action_data in data.get("actions", []):
            if self.instance and "value" in action_data:  # Update path
                action = IntegrationAction.objects.filter(
                    integration_type=self.instance, value=action_data["value"]
                ).first()
                serializer = IntegrationActionCreateUpdateSerializer(
                    instance=action, data=action_data
                ) if action else IntegrationActionCreateUpdateSerializer(data=action_data)
            else:  # Create
                serializer = IntegrationActionCreateUpdateSerializer(data=action_data)
            serializer.is_valid(raise_exception=True)
        if webhook_data := data.get("webhook"):  # Update
            if self.instance and "value" in webhook_data:
                webhook = IntegrationWebhook.objects.get(integration_type=self, value=webhook_data["value"])
                serializer = IntegrationWebhookCreateUpdateSerializer(instance=webhook, data=webhook_data)
            else:  # Create
                serializer = IntegrationWebhookCreateUpdateSerializer(data=webhook_data)
                serializer.is_valid(raise_exception=True)
        return data

    def create(self, validated_data):
        actions = validated_data.pop("actions", [])
        webhook_data = validated_data.pop("webhook", {})
        register_webhook_in_kong = validated_data.pop("register_webhook_in_kong", True)
        # Create the integration type idempotently
        type_slug = validated_data.pop("value")
        with transaction.atomic():
            integration_type, type_created = IntegrationType.objects.update_or_create(value=type_slug, defaults=validated_data)
            # Create or update actions if provided
            for action_params in actions:  # Usually less than 5 actions
                action_slug = action_params.pop("value")
                if crontab_values := action_params.pop("crontab_schedule", None):
                    crontab_schedule = parse_crontab_schedule_from_dict(crontab_values)
                    action_params["crontab_schedule"] = crontab_schedule
                action, created = IntegrationAction.objects.update_or_create(
                    integration_type=integration_type,
                    value=action_slug,
                    defaults=action_params
                )
            # Create or update webhook if provided
            if webhook_data:
                webhook, webhook_created = IntegrationWebhook.objects.update_or_create(
                    integration_type=integration_type,
                    value=webhook_data.pop("value"),
                    defaults=webhook_data
                )
                # Register the integration type in Kong
                if webhook_created and register_webhook_in_kong:  # Register only once on creation
                    register_integration_type_in_kong(integration_type)

        return integration_type


class IntegrationTypeUpdateSerializer(IntegrationTypeIdempotentCreateSerializer):
    actions = IntegrationActionCreateUpdateSerializer(many=True, required=False, write_only=True)
    webhook = IntegrationWebhookCreateUpdateSerializer(required=False, write_only=True)

    class Meta:
        model = IntegrationType
        fields = (
            "name",
            "value",
            "description",
            "actions",
            "webhook",
            "service_url",
        )

    def update(self, instance, validated_data):
        actions = validated_data.pop("actions", [])
        # Update the integration type
        super().update(instance=instance, validated_data=validated_data)
        # Update or Create nested actions if provided
        for action_data in actions:  # Usually less than 5 actions
            IntegrationAction.objects.update_or_create(
                integration_type=instance,
                value=action_data.pop("value"),
                defaults=action_data,
            )
        # Create or update webhook if provided
        if webhook_data := validated_data.get("webhook"):
            webhook, created = IntegrationWebhook.objects.update_or_create(
                integration_type=instance.value,
                value=webhook_data.pop("value"),
                defaults=webhook_data
            )
        return instance


class IntegrationConfigurationRetrieveSerializer(serializers.ModelSerializer):
    action = IntegrationActionSummarySerializer()

    class Meta:
        model = IntegrationConfiguration
        fields = ("id", "integration", "action", "data",)


class WebhookConfigurationRetrieveSerializer(serializers.ModelSerializer):
    webhook = IntegrationWebhookSummarySerializer()

    class Meta:
        model = WebhookConfiguration
        fields = ("id", "integration", "webhook", "data",)


class WebhookConfigurationCreateUpdateSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False, read_only=True)
    integration = serializers.PrimaryKeyRelatedField(required=False, queryset=Integration.objects.all())
    webhook = serializers.PrimaryKeyRelatedField(required=False, queryset=IntegrationWebhook.objects.all())

    class Meta:
        model = WebhookConfiguration
        fields = ["id", "integration", "webhook", "data"]


class RoutingRuleSummarySerializer(serializers.ModelSerializer):

    class Meta:
        model = Route
        fields = ("id", "name")


class IntegrationRetrieveFullSerializer(serializers.ModelSerializer):
    type = IntegrationTypeFullSerializer()
    owner = OwnerSerializer()
    configurations = IntegrationConfigurationRetrieveSerializer(many=True)
    webhook_configuration = WebhookConfigurationRetrieveSerializer()
    default_route = RoutingRuleSummarySerializer(read_only=True)
    status = serializers.SerializerMethodField()
    status_details = serializers.SerializerMethodField()

    class Meta:
        model = Integration
        fields = (
            "id",
            "name",
            "base_url",
            "enabled",
            "type",
            "owner",
            "configurations",
            "webhook_configuration",
            "additional",
            "default_route",
            "status",
            "status_details",
        )

    @staticmethod
    def _integration_status(obj):
        # A view that select_related("...status") has it already; otherwise it is created
        # on first read, as before.
        try:
            return obj.status
        except IntegrationStatus.DoesNotExist:
            integration_status, _ = IntegrationStatus.objects.get_or_create(integration=obj)
            return integration_status

    def get_status(self, obj):
        return self._integration_status(obj).status

    def get_status_details(self, obj):
        return self._integration_status(obj).status_details


class IntegrationConfigurationCreateUpdateSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False)
    integration = serializers.PrimaryKeyRelatedField(required=False, queryset=Integration.objects.all())
    action = serializers.PrimaryKeyRelatedField(required=False, queryset=IntegrationAction.objects.all())

    class Meta:
        model = IntegrationConfiguration
        fields = ["id", "integration", "action", "data"]
        # The model's UniqueConstraint(fields=["integration", "action"]) makes
        # DRF auto-generate a UniqueTogetherValidator, which enforces both
        # fields as required regardless of the explicit required=False above.
        # The parent IntegrationCreateUpdateSerializer injects `integration`
        # from the URL after validation, and `update_or_create(id=...)`
        # plus the DB-level UniqueConstraint enforce uniqueness, so the
        # serializer-level check is redundant.
        validators = []


class IntegrationCreateUpdateSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    configurations = IntegrationConfigurationCreateUpdateSerializer(many=True, required=False)
    webhook_configuration = WebhookConfigurationCreateUpdateSerializer(required=False)
    default_route = RoutingRuleSummarySerializer(read_only=True)
    create_default_route = serializers.BooleanField(write_only=True, default=True)
    create_configurations = serializers.BooleanField(write_only=True, default=True)

    class Meta:
        model = Integration
        fields = (
            "id",
            "name",
            "base_url",
            "enabled",
            "type",
            "owner",
            "configurations",
            "webhook_configuration",
            "default_route",
            "create_default_route",
            "create_configurations"
        )

    def validate(self, data):
        """
        Validate the configurations
        """
        # Skip on PATCHes that don't touch name/type — otherwise a legacy
        # duplicate in the DB would 409 every unrelated update.
        checking_uniqueness = (
            self.instance is None or "name" in data or "type" in data
        )
        if checking_uniqueness:
            name = data.get("name", getattr(self.instance, "name", None))
            integration_type = data.get("type", getattr(self.instance, "type", None))
            if name and integration_type:
                duplicates_qs = Integration.objects.filter(name=name, type=integration_type)
                if self.instance is not None:
                    duplicates_qs = duplicates_qs.exclude(pk=self.instance.pk)
                if duplicates_qs.exists():
                    raise DuplicateIntegrationError(detail={
                        "name": ["A connection with this name already exists for this integration type."]
                    })
        seen_action_ids = set()
        for configuration in data.get("configurations", []):
            if self.instance and "id" in configuration:  # Integration Update
                # Scope to this integration so a config id from another
                # integration can't be repointed (and a missing id surfaces
                # as 400, not 500).
                try:
                    existing_config = self.instance.configurations.get(id=configuration["id"])
                except IntegrationConfiguration.DoesNotExist:
                    raise drf_exceptions.ValidationError(
                        f"Configuration '{configuration['id']}' was not found on this integration."
                    )
                action = existing_config.action
            else:  # Create a new integration or new config
                if "action" not in configuration:
                    raise drf_exceptions.ValidationError("The action id is required.")
                action = configuration["action"]
                # Would collide with the (integration, action) UniqueConstraint
                # and surface as 500. UniqueTogetherValidator is disabled on the
                # nested serializer because it required the `integration` field
                # that the URL already implies.
                if self.instance and self.instance.configurations.filter(action=action).exists():
                    raise drf_exceptions.ValidationError(
                        f"A configuration for action '{action.value}' already exists on this "
                        f"integration. Include 'id' in the payload to update it."
                    )
            if action.id in seen_action_ids:
                raise drf_exceptions.ValidationError(
                    f"Duplicate configurations for action '{action.value}' in the request."
                )
            seen_action_ids.add(action.id)
            configuration_schema = action.schema
            if configuration_schema and not configuration:  # Blank or None
                raise drf_exceptions.ValidationError("The configuration can't be null or empty")
            try:  # Validate schema
                action.validate_configuration(configuration["data"])
            except jsonschema.exceptions.ValidationError as err:
                print(err)
                raise drf_exceptions.ValidationError(detail=f"configuration: {err.message}")
        return data

    def create(self, validated_data):
        configurations = validated_data.pop("configurations", [])
        webhook_configuration = validated_data.pop("webhook_configuration", {})
        create_default_route = validated_data.pop("create_default_route")
        create_configurations = validated_data.pop("create_configurations")
        with transaction.atomic():
            integration_type = validated_data["type"]
            name = validated_data.get("name")
            # Lock IntegrationType + re-check (name, type) inside the txn to
            # close the race two concurrent POSTs would win without a DB
            # UniqueConstraint. Uniqueness doesn't apply when name is blank.
            if name:
                IntegrationType.objects.select_for_update().get(pk=integration_type.pk)
                if Integration.objects.filter(name=name, type=integration_type).exists():
                    raise DuplicateIntegrationError(detail={
                        "name": ["A connection with this name already exists for this integration type."]
                    })
            integration = Integration.objects.create(**validated_data)
            for configuration in configurations:
                IntegrationConfiguration.objects.create(
                    integration=integration,
                    **configuration
                )
            if create_configurations:
                integration.create_missing_configurations()
            if create_default_route:
                ensure_default_route(integration=integration)
            if webhook_configuration and integration.type.webhook:
                WebhookConfiguration.objects.create(
                    integration=integration,
                    webhook=integration.type.webhook,
                    data=webhook_configuration.get("data", {})
                )
        return integration

    def update(self, instance, validated_data):
        configurations = validated_data.pop("configurations", [])
        webhook_configuration = validated_data.pop("webhook_configuration", {})
        # Same lock+recheck as create() when name/type are changing, to close
        # the race between a concurrent PATCH and any other create/update.
        changing_uniqueness_fields = "name" in validated_data or "type" in validated_data
        with transaction.atomic():
            if changing_uniqueness_fields:
                new_type = validated_data.get("type", instance.type)
                new_name = validated_data.get("name", instance.name)
                if new_name:
                    IntegrationType.objects.select_for_update().get(pk=new_type.pk)
                    if Integration.objects.filter(
                        name=new_name, type=new_type
                    ).exclude(pk=instance.pk).exists():
                        raise DuplicateIntegrationError(detail={
                            "name": ["A connection with this name already exists for this integration type."]
                        })
            super().update(instance=instance, validated_data=validated_data)
            for config_data in configurations:
                config_data["integration"] = self.instance
                if config_data.get("id"):
                    # `action` is immutable on id-updates: repointing would
                    # collide with (integration, action) and bypass schema
                    # validation. Portal sometimes echoes it back; drop it.
                    config_data.pop("action", None)
                IntegrationConfiguration.objects.update_or_create(
                    id=config_data.get("id"),
                    defaults=config_data
                )
            if webhook_configuration and instance.type.webhook:
                WebhookConfiguration.objects.update_or_create(
                    integration=self.instance,
                    webhook=self.instance.type.webhook,
                    defaults={"data": webhook_configuration.get("data", {})}
                )
        return instance


class IntegrationSummarySerializer(serializers.ModelSerializer):
    owner = OwnerSummarySerializer(read_only=True)
    type = IntegrationTypeSummarySerializer(read_only=True)
    status = serializers.SerializerMethodField()
    status_details = serializers.SerializerMethodField()

    class Meta:
        model = Integration
        fields = ("id", "name", "owner", "type", "base_url", "status", "status_details", )

    @staticmethod
    def _integration_status(obj):
        # A view that select_related("...status") has it already; otherwise it is created
        # on first read.
        try:
            return obj.status
        except IntegrationStatus.DoesNotExist:
            integration_status, _ = IntegrationStatus.objects.get_or_create(integration=obj)
            return integration_status

    def get_status(self, obj):
        return self._integration_status(obj).status

    def get_status_details(self, obj):
        return self._integration_status(obj).status_details


class IntegrationURLSerializer(serializers.ModelSerializer):

    class Meta:
        model = Integration
        fields = ("id", "base_url",)


class IntegrationOwnerSerializer(serializers.ModelSerializer):

    class Meta:
        model = Organization
        fields = ("id", "name", )


class IntegrationApiKeySerializer(serializers.ModelSerializer):
    class Meta:
        model = Integration
        fields = ("api_key", )


class ConnectionRetrieveSerializer(serializers.ModelSerializer):
    id = serializers.SerializerMethodField()
    provider = serializers.SerializerMethodField()
    destinations = serializers.SerializerMethodField()
    routing_rules = serializers.SerializerMethodField()
    default_route = RoutingRuleSummarySerializer(read_only=True)
    owner = OwnerSerializer()
    status = serializers.SerializerMethodField()

    class Meta:
        model = Integration
        fields = (
            "id",
            "provider",
            "destinations",
            "routing_rules",
            "default_route",
            "owner",
            "status"
        )

    def get_id(self, obj):
        return str(obj.id)

    def get_provider(self, obj):
        return IntegrationSummarySerializer(instance=obj).data

    def get_destinations(self, obj):
        return IntegrationSummarySerializer(instance=obj.destinations, many=True).data

    def get_routing_rules(self, obj):
        return RoutingRuleSummarySerializer(instance=obj.routing_rules, many=True).data

    def get_status(self, obj):
        provider_status, _ = IntegrationStatus.objects.get_or_create(integration=obj)
        if provider_status.status == IntegrationStatus.Status.UNHEALTHY.value:
            return ConnectionStatus.UNHEALTHY.value
        if provider_status.status == IntegrationStatus.Status.DISABLED.value:
            return ConnectionStatus.DISABLED.value
        destination_statuses = []
        for destination in obj.destinations.all():
            destination_status, _ = IntegrationStatus.objects.get_or_create(integration=destination)
            destination_statuses.append(destination_status.status)
        if IntegrationStatus.Status.UNHEALTHY.value in destination_statuses:
            return ConnectionStatus.UNHEALTHY.value
        if IntegrationStatus.Status.DISABLED.value in destination_statuses:
            return ConnectionStatus.NEEDS_REVIEW.value
        return ConnectionStatus.HEALTHY.value


class SourceRetrieveSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    status = serializers.SerializerMethodField()
    provider = serializers.SerializerMethodField()
    destinations = serializers.SerializerMethodField()
    routing_rules = serializers.SerializerMethodField()
    update_frequency = serializers.SerializerMethodField()
    last_update = serializers.SerializerMethodField()

    class Meta:
        model = Source
        fields = (
            "id", "external_id", "name", "status", "provider", "destinations", "routing_rules",
            "update_frequency", "last_update", "created_at", "created_via"
        )
        read_only_fields = ("created_via",)

    def get_status(self, obj):
        # ToDo: revisit this once we implement status at the source level
        return "healthy"

    def get_update_frequency(self, obj):
        try:  # ToDo: revisit this once we implement monitoring & troubleshooting
            source_configuration = obj.configuration
        except SourceConfiguration.DoesNotExist:
            return "unknown"
        else:
            return source_configuration.data.get("report_every", "unknown") if source_configuration else "unknown"

    def get_last_update(self, obj):
        try:  # ToDo: revisit this once we implement monitoring & troubleshooting
            source_state = obj.state
        except SourceState.DoesNotExist:
            return "unknown"
        else:
            return source_state.data.get("last_data_received", "unknown") if obj.state else "unknown"

    def get_provider(self, obj):
        return IntegrationSummarySerializer(instance=obj.integration).data

    def get_destinations(self, obj):
        return IntegrationSummarySerializer(instance=obj.integration.destinations, many=True).data

    def get_routing_rules(self, obj):
        return RoutingRuleSummarySerializer(instance=obj.integration.routing_rules, many=True).data


class SourceCreateSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    # `provider` is not a free naming choice: get_user_org (api/v2/permissions.py) resolves
    # the caller's organization by reading this exact key off the request body. Renaming it
    # returns 403 to org admins with no other symptom.
    provider = serializers.PrimaryKeyRelatedField(
        source="integration", queryset=Integration.objects.all()
    )

    class Meta:
        model = Source
        fields = ("id", "provider", "external_id", "name")
        # A duplicate is a conflict with existing state, not a malformed request, so it is
        # answered 409 in validate()/create() below. DRF would otherwise derive a
        # UniqueTogetherValidator from the model's unique_together and answer 400 first.
        # Dropping the validators moves the uniqueness guarantee to the DB constraint.
        validators = []

    def validate_provider(self, value):
        user = self.context.get("request").user
        if user.is_superuser:
            return value
        if not get_user_integrations_qs(user).filter(id=value.id).exists():
            raise drf_exceptions.ValidationError(
                detail="You don't have enough privileges in the selected provider"
            )
        return value

    @staticmethod
    def _duplicate_error():
        return DuplicateSourceError(detail={
            "external_id": ["A source with this external ID already exists for this provider."]
        })

    def validate(self, attrs):
        integration = attrs.get("integration")
        external_id = attrs.get("external_id")
        if integration and external_id and Source.objects.filter(
            integration=integration, external_id=external_id
        ).exists():
            raise self._duplicate_error()
        return attrs

    def create(self, validated_data):
        # This endpoint is the ONLY writer of "manual" — assigned here rather than
        # accepted from the payload, so the origin can't be forged or edited later.
        validated_data["created_via"] = Source.CreationOrigins.MANUAL
        # The check in validate() loses to a concurrent POST: two clients (or a client and
        # ingestion) both pass it, and the second insert hits the (integration, external_id)
        # unique constraint. That constraint is the only real guard left once validators are
        # off, so its violation answers the same 409 the check does, not a 500. The savepoint
        # keeps the outer ATOMIC_REQUESTS transaction usable after the failed insert.
        try:
            with transaction.atomic():
                return super().create(validated_data)
        except IntegrityError:
            raise self._duplicate_error()

    def to_representation(self, instance):
        return SourceRetrieveSerializer(instance=instance, context=self.context).data


class SourceSummarySerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    last_update = serializers.SerializerMethodField()

    class Meta:
        model = Source
        # created_via rides along so the UI can badge hand-created devices inside a
        # rule's own device list, not only in the full catalogue.
        fields = ("id", "external_id", "name", "last_update", "created_via")
        read_only_fields = ("created_via",)

    def get_last_update(self, obj):
        try:
            source_state = obj.state
        except SourceState.DoesNotExist:
            return "unknown"
        else:
            return source_state.data.get("last_data_received", "unknown")


class DestinationSummarySerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)

    class Meta:
        model = Integration
        fields = ("id", "name")


class SourceFilterSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    destination = DestinationSummarySerializer(read_only=True)
    # Annotated on the queryset; falls back to a COUNT when the serializer is used on an
    # instance straight from a write, where the annotation is absent.
    sources_count = serializers.SerializerMethodField()
    providers = serializers.SerializerMethodField()
    excludes_default_source = serializers.SerializerMethodField()

    class Meta:
        model = SourceFilter
        fields = (
            "id", "destination", "type", "mode", "enabled", "name", "description",
            "sources_count", "providers", "excludes_default_source",
            "include_default_source", "updated_at",
        )

    def get_sources_count(self, obj):
        annotated = getattr(obj, "sources_count", None)
        return annotated if annotated is not None else obj.sources.count()

    @staticmethod
    def _annotated_ids(obj, attribute, fallback):
        # Annotated on the queryset by RouteFiltersView; recomputed when the serializer is
        # used on an instance straight from a write, where the annotation is absent.
        values = getattr(obj, attribute) if hasattr(obj, attribute) else fallback()
        return {str(value) for value in (values or []) if value}

    def _covered_provider_ids(self, obj):
        return self._annotated_ids(
            obj, "provider_ids",
            lambda: obj.covered_providers.values_list("id", flat=True),
        )

    def _provider_ids_naming_their_default_source(self, obj):
        return self._annotated_ids(
            obj, "default_source_provider_ids",
            lambda: obj.sources.filter(
                external_id=DEFAULT_SOURCE_EXTERNAL_ID
            ).values_list("integration_id", flat=True).distinct(),
        )

    def get_providers(self, obj):
        # The set of providers a rule actually covers. A rule only affects the providers
        # whose sources it names, and the paginated source list no longer lets the client
        # work this out for itself.
        provider_ids = self._covered_provider_ids(obj)
        names = dict(self.context.get("provider_names") or {})
        unnamed = provider_ids - names.keys()
        if unnamed:
            names.update({
                str(p.id): p.name for p in Integration.objects.filter(id__in=unnamed)
            })
        return sorted(
            ({"id": pid, "name": names.get(pid, "")} for pid in provider_ids),
            key=lambda provider: (provider["name"], provider["id"]),
        )

    def get_excludes_default_source(self, obj):
        if obj.mode != SourceFilter.FilterModes.WHITELIST:
            return False
        # The flag covers sourceless data at serialization time, so a whitelist
        # only excludes it when the API opted out AND no covered provider lists
        # the stand-in row as plain membership either.
        if obj.include_default_source:
            return False
        # Answered from the rule's own sources, not from whether a `default-source` row
        # exists yet. Ingestion creates that row the first time a provider reports without
        # one, so keying off its existence would stay silent for a whitelist written before
        # any sourceless data arrives, which is exactly when the operator can still fix it.
        # The rule is scoped to the providers it names: one it does not cover is untouched,
        # not omitted.
        return bool(
            self._covered_provider_ids(obj)
            - self._provider_ids_naming_their_default_source(obj)
        )


class BulkPrimaryKeyRelatedField(serializers.Field):
    # One query for the whole id list. The stock many=True relation validates
    # each id with its own get(pk=...), so a write at the 1000-device cap costs
    # 1000 round trips before validate_source_ids even runs.
    default_error_messages = {
        "not_a_list": 'Expected a list of ids but got type "{input_type}".',
        "incorrect_type": "Incorrect type. Expected pk value, received {data_type}.",
        "does_not_exist": 'Invalid pks - objects do not exist: {pk_values}.',
        "max_items": "At most {limit} ids may be submitted.",
    }

    # max_items may be a callable so the limit is read per request, not at
    # import — tests and ops patch the Django setting at runtime.
    def __init__(self, queryset, max_items=None, **kwargs):
        self.queryset = queryset
        self.max_items = max_items
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if not isinstance(data, list):
            self.fail("not_a_list", input_type=type(data).__name__)
        # Checked before resolution: the cap exists to bound work, so an
        # oversized list must fail before it costs a {limit}-sized IN query.
        limit = self.max_items() if callable(self.max_items) else self.max_items
        if limit is not None and len(data) > limit:
            self.fail("max_items", limit=limit)
        keys = []
        for item in data:
            try:
                keys.append(uuid.UUID(str(item)))
            except (ValueError, AttributeError, TypeError):
                self.fail("incorrect_type", data_type=type(item).__name__)
        found = {obj.pk: obj for obj in self.queryset.filter(pk__in=keys)}
        missing = sorted({str(key) for key in keys if key not in found})
        if missing:
            self.fail("does_not_exist", pk_values=", ".join(missing))
        # Original order, de-duplicated — the M2M ignores duplicates anyway.
        seen, resolved = set(), []
        for key in keys:
            if key not in seen:
                seen.add(key)
                resolved.append(found[key])
        return resolved

    # Plain Field.get_value: JSON payloads only — the stock ManyRelatedField's
    # HTML-form handling is deliberately not carried over.
    def to_representation(self, value):
        return [obj.pk for obj in value.all()]


class SourceFilterCreateUpdateSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    destination = serializers.PrimaryKeyRelatedField(queryset=Integration.objects.all())
    # The block cdip-routing reads (RouteRetrieveFullWithFiltersSerializer.get_filters) is
    # keyed by destination alone, so it carries one filter per arrow. The model's unique
    # constraint is wider, reserving room for a second type on the same arrow, so until
    # that wire contract grows a type dimension only list filters may be created: a second
    # type would pass the constraint and then silently displace the list rule from the
    # payload, dropping the whitelist without any error.
    type = serializers.ChoiceField(
        choices=[SourceFilter.SourceFilterTypes.SOURCE_LIST],
        default=SourceFilter.SourceFilterTypes.SOURCE_LIST,
    )
    # Explicit, not model-derived: the column carries no choices (valid modes are
    # per filter type), so this serializer — the list type's — declares its own.
    mode = serializers.ChoiceField(choices=SourceFilter.FilterModes.choices)
    source_ids = BulkPrimaryKeyRelatedField(
        source="sources", queryset=Source.objects.all(), write_only=True,
        max_items=lambda: settings.SOURCE_FILTER_MAX_SOURCES,
        error_messages={
            "max_items": "A filter may reference at most {limit} sources."
        },
    )
    # The rule's provider scope, explicit on the wire (review option 1). Omitted
    # on create it defaults to the submitted sources' providers; omitted on
    # update it inherits the current scope — so removing a provider's last
    # device keeps the provider covered ({P: []}, a whitelist that allows
    # nothing) instead of reopening its feed. Submitted sources' providers are
    # always unioned in; only an explicit provider_ids can shrink the scope.
    provider_ids = BulkPrimaryKeyRelatedField(
        queryset=Integration.objects.all(), write_only=True, required=False,
        max_items=lambda: settings.SOURCE_FILTER_MAX_SOURCES,
    )

    class Meta:
        model = SourceFilter
        fields = (
            "id", "destination", "type", "mode", "enabled", "name", "description",
            "source_ids", "provider_ids", "include_default_source",
        )
        # `selector` is deliberately not exposed. For type="list" the M2M is the single way
        # to say which devices a rule covers; offering both would allow two rules in one row
        # that disagree with each other.

    @property
    def _route(self):
        return self.context["route"]

    def validate_destination(self, value):
        if not self._route.effective_destinations().filter(id=value.id).exists():
            raise drf_exceptions.ValidationError(
                "This destination is not one of the route's destinations."
            )
        return value

    def validate_source_ids(self, value):
        # An empty list is legal only when the rule still covers providers —
        # that cross-field rule lives in validate(). The cap is enforced by the
        # field itself, before the ids resolve.
        provider_ids = set(self._route.effective_providers().values_list("id", flat=True))
        # Reported by id, not by external_id: source_ids resolves against every Source in
        # the system, so echoing the device identifier would hand a caller the name of a
        # device in another organization.
        strangers = sorted(
            {str(s.id) for s in value if s.integration_id not in provider_ids}
        )
        if strangers:
            raise drf_exceptions.ValidationError(
                f"These sources belong to a provider that is not on this route: {strangers}"
            )
        return value

    def validate(self, attrs):
        destination = attrs.get("destination") or getattr(self.instance, "destination", None)
        # `type` carries a model default, so DRF leaves it out of validated_data when the
        # client omits it — the database applies it at save time. Resolving it here keeps
        # the duplicate check looking for the row that will actually be written.
        filter_type = (
            attrs.get("type")
            or getattr(self.instance, "type", None)
            or SourceFilter.SourceFilterTypes.SOURCE_LIST
        )
        duplicates = SourceFilter.objects.filter(
            routing_rule=self._route, destination=destination, type=filter_type
        )
        if self.instance is not None:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise self._duplicate_error()

        # Only `true` is nonsense on a blacklist (sourceless data already passes);
        # an explicit `false` is its natural state, so desired-state clients that
        # always serialize the full field set keep working.
        if attrs.get("include_default_source") is True:
            effective_mode = attrs.get("mode") or getattr(self.instance, "mode", None)
            if effective_mode == SourceFilter.FilterModes.BLACKLIST:
                raise drf_exceptions.ValidationError({
                    "include_default_source": "Only meaningful on a whitelist: a "
                    "blacklist already lets sourceless data through."
                })
        requested_scope = attrs.get("provider_ids")
        submitted_sources = attrs.get("sources")
        if requested_scope is not None:
            route_providers = set(self._route.effective_providers().values_list("id", flat=True))
            strangers = sorted(str(p.id) for p in requested_scope if p.id not in route_providers)
            if strangers:
                raise drf_exceptions.ValidationError({
                    "provider_ids": f"These providers are not on this route: {strangers}"
                })
        if self.instance is not None:
            inherited_scope = self.instance.covered_providers.values_list("id", flat=True)
            kept_providers = self.instance.sources.values_list("integration_id", flat=True)
        else:
            inherited_scope, kept_providers = (), ()
        effective_scope = self._union_scope(
            requested_scope, submitted_sources, inherited_scope, kept_providers
        )
        resolved_sources = (
            submitted_sources if submitted_sources is not None
            else (self.instance.sources.exists() if self.instance else False)
        )
        if not resolved_sources and not effective_scope:
            raise drf_exceptions.ValidationError({
                "source_ids": "At least one source is required, or name the covered "
                              "providers explicitly in provider_ids."
            })
        self._effective_scope_ids = effective_scope
        return attrs

    @staticmethod
    def _duplicate_error():
        return DuplicateSourceFilterError(detail={
            "destination": [
                "This destination already has a filter of this type on this route."
            ]
        })

    @staticmethod
    def _union_scope(requested_scope, submitted_sources, inherited_scope, kept_provider_ids):
        # Union, never implicit shrink: the scope starts from provider_ids when
        # given (the only way to shrink), else from the inherited scope, and the
        # providers of the sources the write KEEPS — the submitted list, or the
        # existing rows when source_ids is omitted — are always unioned in.
        # Widening can only restrict (a newly named provider's unlisted devices
        # stop passing a whitelist), never open a gate, and scope ⊇ sources'
        # providers holds by construction: provider_ids alone can never strand
        # a source outside the scope, which would desync covered_providers from
        # the by_provider block routing reads.
        scope = (
            {p.id for p in requested_scope}
            if requested_scope is not None else set(inherited_scope)
        )
        if submitted_sources is not None:
            scope |= {s.integration_id for s in submitted_sources}
        else:
            scope |= set(kept_provider_ids)
        return scope

    def create(self, validated_data):
        validated_data.pop("provider_ids", None)  # not a model field; resolved in validate()
        validated_data["routing_rule"] = self._route
        # One transaction for row + M2M + scope + audit: a failure after the M2M
        # write must not commit a source list with a stale scope or no log entry -
        # ATOMIC_REQUESTS is off in this project.
        with transaction.atomic():
            instance = self._save_translating_conflicts(super().create, validated_data)
            instance.covered_providers.set(self._effective_scope_ids)
            instance.log_sources_changed(
                added=instance.sources.all(),
                providers_joined_scope=instance.covered_providers.all(),
            )
        return instance

    def update(self, instance, validated_data):
        # A PUT may move the filter onto another destination, so it races the constraint
        # the same way a create does.
        requested_scope = validated_data.pop("provider_ids", None)
        sources_changed = "sources" in validated_data
        with transaction.atomic():
            # Recomputed under the row lock, not reused from validate(): that ran
            # on an unlocked snapshot, so a concurrent write committed in between
            # (an explicit shrink, a source edit) would otherwise be silently
            # reverted by this one.
            SourceFilter.objects.select_for_update().get(pk=instance.pk)
            before = set(instance.sources.all()) if sources_changed else set()
            scope_before = set(instance.covered_providers.all())
            effective_scope = self._union_scope(
                requested_scope,
                validated_data.get("sources") if sources_changed else None,
                {p.pk for p in scope_before},
                instance.sources.values_list("integration_id", flat=True),
            )
            instance = self._save_translating_conflicts(super().update, instance, validated_data)
            if requested_scope is not None or sources_changed:
                instance.covered_providers.set(effective_scope)
            after = set(instance.sources.all()) if sources_changed else before
            scope_after = set(instance.covered_providers.all())
            if before != after or scope_before != scope_after:
                # A provider leaving the scope changes more than membership — on a
                # whitelist it reopens that provider's whole feed — so the audit
                # entry names it, not just the removed devices.
                instance.log_sources_changed(
                    added=after - before, removed=before - after,
                    providers_left_scope=scope_before - scope_after,
                    providers_joined_scope=scope_after - scope_before,
                )
        return instance

    def _save_translating_conflicts(self, write, *args):
        # The check in validate() is not atomic with the write, so a concurrent request
        # reaches unique_source_filter_per_route_destination_type. DRF derives no validator
        # from that constraint (routing_rule is not a serializer field), which leaves the
        # database as the only guard: answer its violation with the 409 validate() promises
        # instead of letting IntegrityError surface as a 500. The savepoint keeps the
        # caller's enclosing transaction usable after the failed write.
        try:
            with transaction.atomic():
                return write(*args)
        except IntegrityError as error:
            # Only the uniqueness race is a 409. The atomic block also covers the
            # sources M2M, so any other integrity failure (a Source deleted between
            # validation and insert, a future constraint) must not be dressed up as
            # a duplicate the client would pointlessly retry.
            constraint = getattr(getattr(error.__cause__, "diag", None), "constraint_name", None)
            if constraint == "unique_source_filter_per_route_destination_type":
                raise self._duplicate_error()
            raise

    def to_representation(self, instance):
        return SourceFilterSerializer(instance=instance, context=self.context).data


# All stream types the platform routes (GUNDI-5548: includes txt, obvu, att —
# not just the event/observation types the portal UI edits).
FIELD_MAPPING_ACTION_TYPES: frozenset[str] = frozenset(
    stream_type.value for stream_type in StreamPrefixEnum
)


# ---- Schema validation for RouteConfiguration.data["field_mappings"] ------
#
# Tree shape (3 nesting levels):
#   { PROVIDER_UUID: { action_type: { DESTINATION_UUID: rule } } }
# Each helper validates one level and returns a pure (collected_ids, errors)
# tuple instead of mutating shared state, so the higher-level validator just
# composes them.


def _is_uuid_string(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
    except (ValueError, TypeError):
        return False
    return True


def _check_rule_payload(rule: Any, path: str) -> dict[str, str]:
    """Validate the leaf of the tree — a single field-mapping rule."""
    if not isinstance(rule, dict):
        return {path: "must be an object"}

    destination_field = rule.get("destination_field")
    provider_field = rule.get("provider_field")
    default = rule.get("default")
    map_ = rule.get("map")

    errors: dict[str, str] = {}

    if not (isinstance(destination_field, str) and destination_field):
        errors[f"{path}.destination_field"] = "is required and must be a non-empty string"
    if provider_field is not None and not isinstance(provider_field, str):
        errors[f"{path}.provider_field"] = "must be a string"
    if default is not None and not isinstance(default, str):
        errors[f"{path}.default"] = "must be a string"

    if isinstance(map_, dict):
        all_strings = all(isinstance(k, str) and isinstance(v, str) for k, v in map_.items())
        if not all_strings:
            errors[f"{path}.map"] = "keys and values must be strings"
        if provider_field is None:
            errors[f"{path}.provider_field"] = "is required when 'map' is present"
    elif map_ is not None:
        errors[f"{path}.map"] = "must be an object"

    if default is None and map_ is None:
        errors[path] = "must define at least one of 'default' or 'map'"

    return errors


def _validate_destinations_block(
    by_destination: Any, path: str
) -> tuple[set[str], dict[str, str]]:
    """Validate the destination-keyed dict under a single (provider, action_type)."""
    if not isinstance(by_destination, dict):
        return set(), {path: "must be an object keyed by destination UUID"}

    destination_ids: set[str] = set()
    errors: dict[str, str] = {}
    for destination_id, rule in by_destination.items():
        destination_path = f"{path}.{destination_id}"
        if not _is_uuid_string(destination_id):
            errors[destination_path] = "key must be a valid UUID"
            continue
        destination_ids.add(str(destination_id))
        errors.update(_check_rule_payload(rule, destination_path))
    return destination_ids, errors


def _validate_actions_block(by_action: Any, path: str) -> tuple[set[str], dict[str, str]]:
    """Validate the action-type-keyed dict under a single provider."""
    if not isinstance(by_action, dict):
        return set(), {path: "must be an object keyed by action type"}

    destination_ids: set[str] = set()
    errors: dict[str, str] = {}
    for action_type, by_destination in by_action.items():
        action_path = f"{path}.{action_type}"
        if action_type not in FIELD_MAPPING_ACTION_TYPES:
            errors[action_path] = f"must be one of {sorted(FIELD_MAPPING_ACTION_TYPES)}"
            continue
        block_ids, block_errors = _validate_destinations_block(by_destination, action_path)
        destination_ids |= block_ids
        errors.update(block_errors)
    return destination_ids, errors


def _find_unknown_integration_ids(referenced_ids: Iterable[str]) -> set[str]:
    referenced = set(referenced_ids)
    if not referenced:
        return set()
    existing = {
        str(pk)
        for pk in Integration.objects.filter(id__in=referenced).values_list("id", flat=True)
    }
    return referenced - existing


def _validate_field_mappings_schema(field_mappings: Any) -> None:
    """Raise ``serializers.ValidationError`` if ``field_mappings`` violates the schema.

    See Confluence "Field Mappings" for the canonical shape. This function only
    cares about *structural* validity and that referenced UUIDs map to existing
    ``Integration`` rows; the route-context check (provider/destination belong
    to this route) lives in :func:`_validate_field_mappings_in_route_context`.
    """
    if not isinstance(field_mappings, dict):
        raise serializers.ValidationError({"field_mappings": "must be an object"})

    provider_ids: set[str] = set()
    destination_ids: set[str] = set()
    errors: dict[str, str] = {}

    for provider_id, by_action in field_mappings.items():
        provider_path = f"field_mappings.{provider_id}"
        if not _is_uuid_string(provider_id):
            errors[provider_path] = "key must be a valid UUID"
            continue
        provider_ids.add(str(provider_id))
        block_ids, block_errors = _validate_actions_block(by_action, provider_path)
        destination_ids |= block_ids
        errors.update(block_errors)

    if not errors:
        missing = _find_unknown_integration_ids(provider_ids | destination_ids)
        if missing:
            errors["field_mappings"] = f"unknown Integration IDs: {sorted(missing)}"

    if errors:
        raise serializers.ValidationError(errors)


# ---- Route-context cross-check --------------------------------------------


def _find_unknown_destinations(
    provider_id: str, by_action: Any, valid_destination_ids: set[str]
) -> dict[str, str]:
    """Return one error per destination under ``provider_id`` not in ``valid_destination_ids``."""
    return {
        f"field_mappings.{provider_id}.{action_type}.{destination_id}":
            "destination is not in this route's destinations"
        for action_type, by_destination in (by_action or {}).items()
        for destination_id in (by_destination or {})
        if str(destination_id) not in valid_destination_ids
    }


def _validate_field_mappings_in_route_context(
    field_mappings: dict[str, Any],
    provider_ids: set[str],
    destination_ids: set[str],
) -> None:
    """Ensure every provider/destination in ``field_mappings`` belongs to the route."""
    errors: dict[str, str] = {}
    for provider_id, by_action in field_mappings.items():
        provider_path = f"field_mappings.{provider_id}"
        if str(provider_id) not in provider_ids:
            errors[provider_path] = "provider is not in this route's data_providers"
            continue
        errors.update(_find_unknown_destinations(provider_id, by_action, destination_ids))

    if errors:
        raise serializers.ValidationError({"configuration": {"data": errors}})


class RouteConfigurationSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)

    class Meta:
        model = RouteConfiguration
        fields = ["id", "name", "data"]

    def validate_data(self, value: Any) -> Any:
        # The presence of the key — not its truthiness — determines whether the
        # schema check runs. This way ``{"field_mappings": null}`` or
        # ``{"field_mappings": []}`` get rejected instead of silently passing.
        if isinstance(value, dict) and "field_mappings" in value:
            _validate_field_mappings_schema(value["field_mappings"])
        return value


class PKRelatedOrNestedField(serializers.PrimaryKeyRelatedField):
    # This custom field accepts either the id of a related object or a nested serializer
    default_error_messages = {
        'required': _('This field is required.'),
        'does_not_exist': _('Invalid pk "{pk_value}" - object does not exist.'),
        'incorrect_type': _('Incorrect type. Expected pk value, received {data_type}.'),
    }

    def __init__(self, **kwargs):
        self.pk_field = kwargs.pop("pk_field", None)
        self.nested_serializer = kwargs.pop("nested_serializer", None)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if isinstance(data, dict):  # It's a nested object
            return self.nested_serializer.to_internal_value(data=data)
        return super().to_internal_value(data=data)  # It's PK Related Field


class RoutePairConflict(drf_exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "route_pair_exists"
    default_detail = "A route from this provider to this destination already exists."


class RouteCreateUpdateSerializer(serializers.ModelSerializer):
    """A route is an arrow: `provider` and `destination`. One that still lacks an end is a
    draft, stored with `enabled=false`. `data_providers` and `destinations` keep working
    for legacy routes that have not been migrated; a route is never written both ways."""

    id = serializers.UUIDField(read_only=True)
    provider = serializers.PrimaryKeyRelatedField(
        queryset=Integration.objects.all(), required=False, allow_null=True
    )
    destination = serializers.PrimaryKeyRelatedField(
        queryset=Integration.objects.all(), required=False, allow_null=True
    )
    data_providers = serializers.PrimaryKeyRelatedField(
        many=True, queryset=Integration.objects.all(), required=False
    )
    destinations = serializers.PrimaryKeyRelatedField(
        many=True, queryset=Integration.objects.all(), required=False
    )
    configuration = PKRelatedOrNestedField(
        queryset=RouteConfiguration.objects.all(),
        required=False,
        nested_serializer=RouteConfigurationSerializer(required=False)
    )

    class Meta:
        model = Route
        fields = (
            "id",
            "name",
            "owner",
            "provider",
            "destination",
            "enabled",
            "notes",
            "data_providers",
            "destinations",
            "configuration",
            "additional",
            # "filters"  # ToDo: Support "filters" or "rules"
        )
        # Derived from the provider (or destination) when omitted.
        extra_kwargs = {"name": {"required": False}, "owner": {"required": False}}
        # DRF would turn the unique pair into a validator that requires both ends, which
        # drafts do not have; _validate_graph_shape checks the pair and answers 409.
        validators = []

    def _validate_integrations_selection(self, integration_ids):
        user = self.context.get("request").user
        if user.is_superuser:  # Superusers can do anything
            return integration_ids
        # Other users can only select integrations within their organizations
        user_managed_integrations = get_user_integrations_qs(user)
        if user_managed_integrations.filter(id__in=[i.id for i in integration_ids]).count() != len(integration_ids):
            raise drf_exceptions.ValidationError(
                detail=f"You don't have enough privileges in at least one of the selected destinations"
            )
        return integration_ids

    def validate_provider(self, value):
        if value is not None:
            self._validate_integrations_selection(integration_ids=[value])
        return value

    def validate_destination(self, value):
        if value is not None:
            self._validate_integrations_selection(integration_ids=[value])
        return value

    def validate_data_providers(self, value):
        # Check if the user is allowed to manage the selected data providers
        return self._validate_integrations_selection(integration_ids=value)

    def validate_destinations(self, value):
        # Check if the user is allowed to manage the selected destinations
        return self._validate_integrations_selection(integration_ids=value)

    def validate_configuration(self, value: Any) -> Any:
        """Run nested config validation eagerly; defer the save to create/update.

        If a dict comes in we either reuse the route's existing
        ``RouteConfiguration`` (for PATCH on a route that already has one) or
        instantiate a fresh one. The save is deferred so ``validate()`` can run
        route-context checks before any DB write happens.
        """
        if not isinstance(value, dict):
            return value
        existing = self.instance.configuration if self.instance else None
        nested = RouteConfigurationSerializer(
            instance=existing, data=value, partial=existing is not None,
        )
        nested.is_valid(raise_exception=True)
        return nested

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.is_graph_row:
            data["data_providers"] = [str(i.pk) for i in instance.effective_providers()]
            data["destinations"] = [str(i.pk) for i in instance.effective_destinations()]
            user = getattr(self.context.get("request"), "user", None)
            ends = [i for i in (instance.provider, instance.destination) if i]
            if user is not None and ends:
                visible = provider_views.visible_integration_ids(user, [i.pk for i in ends])
                data["name"] = provider_views.display_route_name(instance, visible)
        return data

    def _validate_graph_shape(self, attrs: dict) -> dict:
        graph_input = "provider" in attrs or "destination" in attrs
        legacy_input = "data_providers" in attrs or "destinations" in attrs
        instance = self.instance
        if graph_input and legacy_input:
            raise drf_exceptions.ValidationError(
                "Send provider and destination, or data_providers and destinations, not both."
            )
        if instance is None and not (graph_input or legacy_input):
            raise drf_exceptions.ValidationError(
                "A route needs at least a provider or a destination."
            )
        if instance is None and legacy_input:
            missing = {
                field: "This field is required."
                for field in ("owner", "name", "data_providers", "destinations")
                if attrs.get(field) in (None, "")
            }
            if missing:
                raise drf_exceptions.ValidationError(missing)
        if instance is not None and instance.is_graph_row and legacy_input:
            raise drf_exceptions.ValidationError(
                "This route has one provider and one destination: use provider and destination."
            )
        if instance is not None and not instance.is_graph_row and graph_input:
            raise drf_exceptions.ValidationError(
                "This route has not been migrated: use data_providers and destinations."
            )
        if legacy_input or (instance is not None and not instance.is_graph_row):
            # routing ignores `enabled` on an unmigrated route: storing False would only mislead
            if attrs.get("enabled") is False:
                raise drf_exceptions.ValidationError(
                    {"enabled": "This route has not been migrated and cannot be switched off."}
                )
            return attrs

        provider = attrs["provider"] if "provider" in attrs else getattr(instance, "provider", None)
        destination = (
            attrs["destination"] if "destination" in attrs else getattr(instance, "destination", None)
        )
        # a draft keeps its graph identity through the end it has; clearing the last one would
        # leave a row that looks like an unmigrated legacy route. A migrated draft with no end
        # (legacy_route_id set) keeps its marker.
        if provider is None and destination is None and not (
            instance is not None and instance.legacy_route_id
        ):
            raise drf_exceptions.ValidationError(
                "A route needs at least a provider or a destination."
            )
        if provider is not None and provider == destination:
            raise drf_exceptions.ValidationError("A route cannot connect an integration to itself.")
        complete = provider is not None and destination is not None
        if "enabled" in attrs:
            enabled = attrs["enabled"]
        else:
            enabled = instance.enabled if instance is not None else complete
            attrs["enabled"] = enabled
        # The database cannot enforce this one: legacy rows default to enabled.
        if enabled and not complete:
            raise drf_exceptions.ValidationError(
                {"enabled": "A route needs a provider and a destination before it can be enabled."}
            )
        if complete:
            clash = Route.objects.filter(provider=provider, destination=destination)
            if instance is not None:
                clash = clash.exclude(pk=instance.pk)
            # a legacy route still delivering this pair would keep delivering when the arrow is off
            legacy_clash = Route.objects.filter(
                **UNTOUCHED_LEGACY, superseded=False, data_providers=provider, destinations=destination
            )
            if clash.exists() or legacy_clash.exists():
                raise RoutePairConflict()
        if instance is None:
            anchor = provider or destination
            attrs.setdefault("owner", anchor.owner)
            if not attrs.get("name"):
                attrs["name"] = provider_views.auto_route_name(
                    provider.name if provider else None, destination.name if destination else None
                )
                attrs["name_is_auto"] = True
        elif "name" in attrs:
            if attrs["name"] != instance.name:
                attrs["name_is_auto"] = False
        elif instance.name_is_auto and ("provider" in attrs or "destination" in attrs):
            attrs["name"] = provider_views.auto_route_name(
                provider.name if provider else None, destination.name if destination else None
            )
        return attrs

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        attrs = self._validate_graph_shape(attrs)
        field_mappings = self._extract_field_mappings(attrs)
        if field_mappings is None and self.instance is not None and self.instance.configuration_id and (
            "provider" in attrs or "destination" in attrs
        ):
            # moving an end leaves the stored mappings keyed to the old pair, which routing
            # would not find: they must be replaced in the same request
            field_mappings = (self.instance.configuration.data or {}).get("field_mappings")
        if not field_mappings:
            return attrs
        _validate_field_mappings_in_route_context(
            field_mappings,
            provider_ids=self._resolve_relation_ids(attrs, "data_providers"),
            destination_ids=self._resolve_relation_ids(attrs, "destinations"),
        )
        return attrs

    @staticmethod
    def _extract_field_mappings(attrs: dict) -> dict[str, Any] | None:
        # Configuration can arrive either as a nested (unsaved) serializer or
        # as an already-resolved ``RouteConfiguration`` instance (when the
        # client passes a UUID). Both paths must trigger the route-context
        # cross-check; otherwise an existing config with mismatched UUIDs
        # could be attached and bypass validation.
        nested = attrs.get("configuration")
        if isinstance(nested, RouteConfigurationSerializer):
            data = nested.validated_data.get("data") or {}
        elif isinstance(nested, RouteConfiguration):
            data = nested.data or {}
        else:
            return None
        return data.get("field_mappings")

    def _resolve_relation_ids(self, attrs: dict, field_name: str) -> set[str]:
        """Return the set of related Integration ids for a Route M2M field.

        Falls back to the stored values on the instance when the field isn't in
        ``attrs`` (the usual case for a partial update).
        """
        fk_name = {"data_providers": "provider", "destinations": "destination"}[field_name]
        if fk_name in attrs:
            return {str(attrs[fk_name].id)} if attrs[fk_name] else set()
        provided = attrs.get(field_name)
        if provided is not None:
            return {str(item.id) for item in provided}
        if self.instance is None:
            return set()
        effective = (
            self.instance.effective_providers()
            if fk_name == "provider"
            else self.instance.effective_destinations()
        )
        return {str(item.id) for item in effective}

    @staticmethod
    def _materialize_configuration(value: Any) -> Any:
        """Save a deferred ``RouteConfigurationSerializer`` and unwrap to a model
        instance suitable for FK assignment. Anything else is returned as-is."""
        if isinstance(value, RouteConfigurationSerializer):
            value.save()
            return value.instance
        return value

    def _materialize_validated_data(self, validated_data: dict) -> dict:
        if "configuration" not in validated_data:
            return validated_data
        return {
            **validated_data,
            "configuration": self._materialize_configuration(validated_data["configuration"]),
        }

    def create(self, validated_data: dict) -> Route:
        validated_data = self._materialize_validated_data(validated_data)
        if "configuration" not in validated_data:
            # A new out-route starts from the provider's shared settings; a return route
            # keeps its own, so it gets none.
            request = self.context.get("request")
            inherited = provider_views.settings_for_new_route(
                validated_data.get("provider"),
                validated_data.get("destination"),
                getattr(request, "user", None),
            )
            if inherited:
                validated_data["configuration"] = inherited
        return super().create(validated_data)

    def update(self, instance: Route, validated_data: dict) -> Route:
        # Only an update that touches the route's own M2Ms can orphan a filter;
        # a name-only PATCH must not pay for (or race with) the prune.
        shape_changed = any(
            key in validated_data
            for key in ("destinations", "data_providers", "provider", "destination")
        )
        with transaction.atomic():
            route = super().update(instance, self._materialize_validated_data(validated_data))
            if shape_changed:
                self._prune_filters(route)
        return route

    @staticmethod
    def _prune_filters(route: Route) -> None:
        """Drop the parts of a route's filters that the route no longer covers.

        Narrowing `destinations` or `data_providers` only rewrites the route's own M2M rows.
        A SourceFilter points at the Integration, which still exists, so the rule survives:
        it keeps shipping in the block routing reads, it can no longer be saved back through
        the API, and re-adding the destination silently puts the old rule back in force on
        an arrow the operator believes is new.
        """
        # Instance deletes, not a queryset delete: ChangeLogMixin only logs from the
        # overridden delete(), so a bulk delete would erase a whole rule - a larger
        # policy change than the membership edits that are audited - without a trace.
        for source_filter in route.source_filters.exclude(
            destination__in=route.effective_destinations()
        ):
            source_filter.delete()
        for source_filter in route.source_filters.all():
            orphaned = list(
                source_filter.sources.exclude(
                    integration__in=route.effective_providers()
                )
            )
            # A provider leaving the route leaves the rule's scope with it — unlike a
            # source-delete cascade, which empties the list but keeps the provider covered.
            off_route = list(
                source_filter.covered_providers.exclude(
                    id__in=route.effective_providers()
                )
            )
            if orphaned:
                source_filter.sources.remove(*orphaned)
            if off_route:
                source_filter.covered_providers.remove(*off_route)
            if orphaned or off_route:
                # `or off_route`: a cascade-emptied provider has no orphaned sources
                # left, yet its departure from the scope is the policy change worth
                # recording - on a whitelist it is the whole feed.
                source_filter.log_sources_changed(
                    removed=orphaned, cause="provider_removed_from_route",
                    providers_left_scope=off_route,
                )


class _RouteListSerializer(serializers.ListSerializer):
    """Looks up, once per page, which integrations the user can see, to keep another
    organization's integrations out of the rows."""

    def to_representation(self, data):
        data = list(data)
        user = getattr(self.context.get("request"), "user", None)
        if user is not None:
            ends = {i for r in data for i in (r.provider_id, r.destination_id) if i}
            self.context["visible_integrations"] = provider_views.visible_integration_ids(user, ends)
            self.context["checked_integrations"] = set(ends)
        return super().to_representation(data)


class RouteRetrieveFullSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    # Lists with one element for an arrow, so clients (and cdip-routing) keep reading the
    # same shape as before the route became one provider and one destination.
    data_providers = serializers.SerializerMethodField()
    destinations = serializers.SerializerMethodField()
    provider = IntegrationSummarySerializer(read_only=True)
    destination = IntegrationSummarySerializer(read_only=True)
    configuration = RouteConfigurationSerializer()
    is_draft = serializers.BooleanField(read_only=True)
    return_of = serializers.SerializerMethodField()

    class Meta:
        model = Route
        list_serializer_class = _RouteListSerializer
        fields = (
            "id",
            "name",
            "owner",
            "provider",
            "destination",
            "enabled",
            "notes",
            "is_draft",
            "return_of",
            "data_providers",
            "destinations",
            "configuration",
            "additional",
            # No "filters" here on purpose — see RouteDetailSerializer.
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        user = getattr(self.context.get("request"), "user", None)
        if user is None or not instance.is_graph_row:
            return data
        # An integration the user cannot see is an id and nothing more, as in the walk: a route
        # is visible by its owner, but its ends may belong to another organization. A route not
        # yet migrated keeps listing its ends as before.
        ends = [data[key] for key in ("provider", "destination") if data.get(key)]
        ends += data["data_providers"] + data["destinations"]
        ids = {uuid.UUID(str(end["id"])) for end in ends}
        visible = self.context.setdefault("visible_integrations", set())
        missing = ids - visible - self.context.setdefault("checked_integrations", set())
        if missing:
            visible |= provider_views.visible_integration_ids(user, missing)
            self.context["checked_integrations"] |= missing
        for key in ("provider", "destination"):
            if data.get(key) and uuid.UUID(str(data[key]["id"])) not in visible:
                data[key] = {"id": data[key]["id"]}
        for key in ("data_providers", "destinations"):
            data[key] = [end for end in data[key] if uuid.UUID(str(end["id"])) in visible]
        data["name"] = provider_views.display_route_name(instance, visible)
        return data

    def get_data_providers(self, obj):
        # a graph row already holds its provider (the views select_related it): no query per route
        if obj.is_graph_row:
            instance = [obj.provider] if obj.provider_id else []
        else:
            instance = obj.effective_providers()
        return IntegrationSummarySerializer(instance=instance, many=True).data

    def get_destinations(self, obj):
        if obj.is_graph_row:
            instance = [obj.destination] if obj.destination_id else []
        else:
            instance = obj.effective_destinations()
        return IntegrationSummarySerializer(instance=instance, many=True).data

    def get_return_of(self, obj):
        # The views annotate it; a freshly saved instance (create, update) does not carry it.
        if hasattr(obj, "return_of_id"):
            original_id = obj.return_of_id
        else:
            original_id = provider_views.return_of(obj) if obj.provider_id and obj.destination_id else None
        return str(original_id) if original_id else None


class RouteDetailSerializer(RouteRetrieveFullSerializer):
    """Route retrieve, carrying the filter block cdip-routing evaluates.

    Separate from the list representation because a route may hold several filters of up to
    SOURCE_FILTER_MAX_SOURCES devices each, and a page of routes would multiply that for a
    view that never needs the device lists.
    """

    filters = serializers.SerializerMethodField()

    class Meta(RouteRetrieveFullSerializer.Meta):
        fields = RouteRetrieveFullSerializer.Meta.fields + ("filters",)

    def get_filters(self, obj):
        # Grouped by provider on the wire although the model is not. `external_id` is unique
        # only within a provider, so a flat list would let a second provider's
        # identically-named device satisfy a whitelist written for the first. The provider
        # keys are also the scope of the rule: a provider absent from the map is untouched
        # by it.
        filters = {}
        destination_ids = {destination.id for destination in obj.effective_destinations()}
        for source_filter in obj.source_filters.all():
            # Keyed by destination, so only one filter per arrow fits. Other types describe
            # their selection in `selector`, which this block does not carry, and emitting
            # one here would displace the list rule for the same destination.
            if source_filter.type != SourceFilter.SourceFilterTypes.SOURCE_LIST:
                continue
            # Route update prunes filters whose destination it drops, but a removal that
            # bypasses the API (the admin, a shell, a data migration) leaves the row
            # pointing at an Integration that still exists, so nothing deletes it. Routing
            # is never told to filter an arrow the route no longer has.
            if source_filter.destination_id not in destination_ids:
                continue
            # Seeded from the persisted scope: a covered provider with no surviving
            # sources ships as [] (a whitelist that allows nothing), not as absent
            # (a rule that doesn't speak). Deleting the last allowed device must
            # never open the gate for the provider's other devices.
            # .all() so the view's prefetch is honoured; values_list would re-query.
            by_provider = {
                str(provider.id): []
                for provider in source_filter.covered_providers.all()
            }
            for source in source_filter.sources.all():
                by_provider.setdefault(str(source.integration_id), []).append(
                    source.external_id
                )
            # Whitelists cover sourceless data unless the API opted out:
            # "default-source" joins each covered provider's list here, at
            # serialization time - never as membership, so device lists and
            # counters in the portal stay untouched. Deduped because a rule
            # can also hold the stand-in row as a plain member.
            if (
                source_filter.mode == SourceFilter.FilterModes.WHITELIST
                and source_filter.include_default_source
            ):
                for external_ids in by_provider.values():
                    if DEFAULT_SOURCE_EXTERNAL_ID not in external_ids:
                        external_ids.append(DEFAULT_SOURCE_EXTERNAL_ID)
            filters[str(source_filter.destination_id)] = {
                "type": source_filter.type,
                "mode": source_filter.mode,
                "enabled": source_filter.enabled,
                "by_provider": by_provider,
            }
        return filters


class KeyRelatedField(serializers.RelatedField):
    """
    Similar to a PKRelatedField but supports using any other non-unique column as related key.
    If there are many related objects it returns the first one.
    """
    default_error_messages = {
        'required': _('This field is required.'),
        'does_not_exist': _('Invalid key "{key_value}" - object does not exist.'),
        'incorrect_type': _('Incorrect type. Expected uuid value, received {data_type}.'),
    }

    def __init__(self, **kwargs):
        self.key_field = kwargs.pop('key_field', None)
        assert self.key_field is not None, 'The `key_field` argument is required.'
        super().__init__(**kwargs)

    def use_pk_only_optimization(self):
        return True

    def to_internal_value(self, data):
        data = self.key_field.to_internal_value(data)
        try:
            related_object = self.get_queryset().filter(**{self.key_field: data}).first()
        except (TypeError, ValueError):
            self.fail('incorrect_type', data_type=type(data).__name__)
        else:
            if not related_object:
                self.fail('does_not_exist', key_value=data)
            return related_object

    def to_representation(self, value):
        return getattr(value, self.key_field)


class GundiTraceSerializer(serializers.Serializer):

    def get_fields(self):
        fields = super().get_fields()

        # Reduce foreign key fields to just the ID
        # TODO: determine if we can provide a queryset for these fields that honors a user's permissions
        fields['integration'] = serializers.CharField(
            write_only=True,
            required=False,
            help_text="Integration ID (UUID)"
        )
        fields['related_to'] = serializers.CharField(
            write_only=True,
            required=False,
            help_text="Related GundiTrace ID (UUID)"
        )

        return fields

    object_id = serializers.UUIDField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True, source="object_updated_at")
    source = serializers.CharField(
        write_only=True,
        default=DEFAULT_SOURCE_EXTERNAL_ID
    )

    def validate(self, data):
        # Check the integration id
        request = self.context["request"]
        if integration := data.get("integration"):
            # Handle both string ID and object cases
            if isinstance(integration, str):
                # Convert string ID to Integration object
                try:
                    integration_obj = Integration.objects.get(id=integration)
                    data["integration"] = integration_obj
                    if not request.integration_id or request.integration_id != str(integration_obj.id):
                        raise drf_exceptions.ValidationError(detail=f"Your API Key is not authorized for the integration_id")
                except (ValueError, Integration.DoesNotExist, django_exceptions.ValidationError):
                    raise drf_exceptions.ValidationError(detail=f"Invalid integration ID: {integration}")
            else:
                # Integration is already an object
                if not request.integration_id or request.integration_id != str(integration.id):
                    raise drf_exceptions.ValidationError(detail=f"Your API Key is not authorized for the integration_id")
        elif request.integration_id:
            try:
                data["integration"] = Integration.objects.get(id=request.integration_id)
            except Integration.DoesNotExist:
                raise drf_exceptions.ValidationError(detail=f"Cannot find the integration associated with this API Key.")
        else:
            raise drf_exceptions.ValidationError(detail=f"This API Key isn't associated with an integration.")
        return data


class EventBulkCreateUpdateSerializer(serializers.ListSerializer):
    """
    Custom Serializer to support bulk creation of events
    """

    def create(self, validated_data):
        events = [self.child.create(attrs) for attrs in validated_data]
        try:
            new_events = GundiTrace.objects.bulk_create(events)
        except IntegrityError as e:
            raise drf_exceptions.ValidationError(e)
        else:
            # Publish messages to a topic to be processed by routing services
            event_ids = [str(event.object_id) for event in new_events]
            send_events_to_routing(
                events=validated_data,
                gundi_ids=event_ids
            )
        return new_events

    def update(self, instance, validated_data):
        pass


class EventCreateUpdateSerializer(GundiTraceSerializer):
    object_type = serializers.HiddenField(default=StreamPrefixEnum.event.value)
    title = serializers.CharField(write_only=True, required=False)
    recorded_at = serializers.DateTimeField(write_only=True)
    location = serializers.JSONField(write_only=True, required=False)
    geometry = serializers.JSONField(write_only=True, required=False)
    event_type = serializers.CharField(write_only=True, required=False)
    event_details = serializers.JSONField(write_only=True, required=False)
    annotations = serializers.JSONField(write_only=True, required=False)
    status = serializers.CharField(write_only=True, required=False)
    # Pass-through fields: not persisted on the GundiTrace, but accepted on PATCH
    # so they flow through to the EventUpdate.changes dict for downstream routing.
    # Used by provider runners that need to forward field-level edits and per-note
    # additions to destination integrations (e.g. ER → CMORE comments).
    # Checked here, on create and update, because this is the only point where
    # the caller can be told: a value the destination rejects otherwise fails
    # at delivery, long after this request returned.
    priority = serializers.ChoiceField(
        choices=[p.value for p in EventPriority],
        write_only=True,
        required=False,
        error_messages={
            "invalid_choice": "priority must be one of "
            + ", ".join(str(p.value) for p in EventPriority)
            + ". Leave it out to keep the destination's default."
        },
    )
    notes = serializers.JSONField(write_only=True, required=False)
    # Provider-injected origin metadata (gundi-core 1.12.0+). Lets a provider
    # runner attach things like a deep-link URL back to the source system's UI
    # so destination integrations can render a cross-reference click-through.
    # Distinct from event_details (which holds the event's domain data); the
    # field is pass-through only and not persisted on GundiTrace.
    provider_metadata = serializers.JSONField(write_only=True, required=False)

    class Meta:
        list_serializer_class = EventBulkCreateUpdateSerializer

    def validate_location(self, value):
        # I must contain lat and lon and other extra fields are accepted
        if "lat" not in value or "lon" not in value:
            raise drf_exceptions.ValidationError(detail=f"'location' requires 'lat' and 'lon'.")
        if not are_valid_coordinates(value["lat"], value["lon"]):
            raise drf_exceptions.ValidationError(detail=f"'location' requires valid 'lat' and 'lon' coordinates.")
        return value

    def validate_geometry(self, value):
        # ToDo: Validate that it's a valid geojson
        return value

    def create(self, validated_data):
        user = self.context["request"].user
        # Store the user when possible. API Key authenticated requests are not related to a user
        created_by = user if user and not user.is_anonymous else None
        # Don't save to the DB if it's a bulk create
        instance = GundiTrace(
            # We save only IDs, no sensitive data is saved
            data_provider=validated_data["integration"],
            related_to=validated_data.get("related_to"),
            source=validated_data["source"],
            object_type=validated_data["object_type"],
            created_by=created_by
            # Other fields are filled in later by the routing services
        )
        # Save if it's a single object create request
        if isinstance(self._kwargs["data"], dict):
            instance.save()
            send_events_to_routing(
                events=[validated_data],
                gundi_ids=[str(instance.object_id)]
            )
        return instance

    def validate(self, data):
        data = super().validate(data)
        # Get or create sources as they are discovered
        if not self.instance:
            source, created = Source.objects.get_or_create(
                integration=data["integration"],
                external_id=data.get("source", DEFAULT_SOURCE_EXTERNAL_ID)
            )
            data["source"] = source
        return data

    def update(self, traces, validated_data):
        trace = traces.first()  # For the user it's a single update
        # Add a timestamp to all the traces in case of multiple destinations
        traces.update(object_updated_at=datetime.now(tz=trace.created_at.tzinfo))
        # Routing services take care of sending updates for each destination as needed
        send_event_update_to_routing(
            event_trace=trace,
            event_changes=validated_data
        )
        return trace


class ObservationBulkCreateSerializer(serializers.ListSerializer):
    """
    Custom Serializer to support bulk creation of observations
    """

    def create(self, validated_data):
        observations = [self.child.create(attrs) for attrs in validated_data]
        try:
            new_observations = GundiTrace.objects.bulk_create(observations)
        except IntegrityError as e:
            raise drf_exceptions.ValidationError(e)
        else:
            # Publish messages to a topic to be processed by routing services
            observation_ids = [str(event.object_id) for event in new_observations]
            send_observations_to_routing(
                observations=validated_data,
                gundi_ids=observation_ids
            )
        return new_observations

    def update(self, instance, validated_data):
        pass


class ObservationCreateSerializer(GundiTraceSerializer):
    object_type = serializers.HiddenField(default=StreamPrefixEnum.observation.value)
    type = serializers.CharField(write_only=True, required=False)
    subject_type = serializers.CharField(write_only=True, required=False)
    source_name = serializers.CharField(write_only=True, required=False)
    recorded_at = serializers.DateTimeField(write_only=True)
    location = serializers.JSONField(write_only=True, required=True)
    additional = serializers.JSONField(write_only=True, required=False)
    annotations = serializers.JSONField(write_only=True, required=False)

    class Meta:
        list_serializer_class = ObservationBulkCreateSerializer

    def validate_location(self, value):
        # I must contain lat and lon and other extra fields are accepted
        if "lat" not in value or "lon" not in value:
            raise drf_exceptions.ValidationError(detail=f"'location' requires 'lat' and 'lon'.")
        if not are_valid_coordinates(value["lat"], value["lon"]):
            raise drf_exceptions.ValidationError(detail=f"'location' requires valid 'lat' and 'lon' coordinates.")
        return value

    def create(self, validated_data):
        user = self.context["request"].user
        # Store the user when possible. API Key authenticated requests are not related to a user
        created_by = user if user and not user.is_anonymous else None
        # Don't save to the DB if it's a bulk create
        instance = GundiTrace(
            # We save only IDs, no sensitive data is saved
            data_provider=validated_data["integration"],
            related_to=validated_data.get("related_to"),
            source=validated_data["source"],
            object_type=validated_data["object_type"],
            created_by=created_by
            # Other fields are filled in later by the routing services
        )
        # Save if it's a single object create request
        if isinstance(self._kwargs["data"], dict):
            instance.save()
            send_observations_to_routing(
                observations=[validated_data],
                gundi_ids=[str(instance.object_id)]
            )
        return instance

    def validate(self, data):
        data = super().validate(data)
        # Get or create sources as they are discovered
        source, created = Source.objects.get_or_create(
            integration=data["integration"],
            external_id=data.get("source", DEFAULT_SOURCE_EXTERNAL_ID),
            defaults={
                "name": data.get("source_name", "")
            }
        )
        data["source"] = source
        return data

    def update(self, instance, validated_data):
        pass  # ToDo: Implement if we decide to support updating tracking data


class EventAttachmentListSerializer(serializers.ListSerializer):
    """
    Custom Serializer to support bulk creation of events
    """

    def create(self, validated_data):
        attachments = [
            self.child.create(data) for data in validated_data
        ]

        try:  # Write to the database
            new_attachments = GundiTrace.objects.bulk_create(attachments)
        except IntegrityError as e:
            raise drf_exceptions.ValidationError(e)
        else:
            attachment_ids = [str(att.object_id) for att in new_attachments]
            # Publish messages to a topic to be processed by routing services
            send_attachments_to_routing(
                attachments_data=validated_data,
                gundi_ids=attachment_ids
            )
            return new_attachments

    def update(self, instance, validated_data):
        pass


class EventAttachmentSerializer(GundiTraceSerializer):
    source = serializers.CharField(
        write_only=True,
        required=False,
    )
    file = serializers.FileField(write_only=True)
    integration = serializers.PrimaryKeyRelatedField(
        write_only=True,
        required=False,
        queryset=Integration.objects.all()
    )

    class Meta:
        list_serializer_class = EventAttachmentListSerializer

    def create(self, validated_data):
        user = self.context["request"].user
        created_by = user if user and not user.is_anonymous else None
        # Don't save to teh DB if it's a bulk create
        instance = GundiTrace(
            # We save only IDs, no sensitive data is saved
            data_provider=validated_data.get("integration"),
            related_to=validated_data.get("related_to"),
            object_type=StreamPrefixEnum.attachment.value,
            created_by=created_by
            # Other fields are filled in later by the routing services
        )
        # Save if it's a single object create request
        if isinstance(self._kwargs["data"], dict):
            instance.save()
            send_attachments_to_routing(
                attachments_data=[validated_data],
                gundi_ids=[str(instance.object_id)]
            )
        return instance

    def validate(self, data):
        data = super().validate(data)
        if not data.get("related_to"):
            # Relate the attachment to the current event
            data["related_to"] = GundiTrace.objects.filter(
                object_id=self.context["view"].kwargs["event_pk"]
            ).first().object_id
        # ToDo: Get source from id from the related event?
        return data


class TextMessageBulkCreateSerializer(serializers.ListSerializer):
    """
    Custom Serializer to support bulk creation of text messages
    """

    def create(self, validated_data):
        messages = [
            self.child.create(data) for data in validated_data
        ]

        try:  # Write to the database
            messages = GundiTrace.objects.bulk_create(messages)
        except IntegrityError as e:
            raise drf_exceptions.ValidationError(e)
        else:
            message_ids = [str(msg.object_id) for msg in messages]
            # Publish messages to a topic to be processed by routing services
            send_text_messages_to_routing(
                text_messages=validated_data,
                gundi_ids=message_ids
            )
            return messages

    def update(self, instance, validated_data):
        pass


class TextMessageSerializer(GundiTraceSerializer):
    sender = serializers.CharField(
        write_only=True,
        required=True,
    )
    recipients = serializers.ListField(  # ToDo: support alias device_ids
        write_only=True,
        required=True,
        child=serializers.CharField()
    )
    text = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        allow_null=True,
        default=""  # Default to empty string
    )
    recorded_at = serializers.DateTimeField(
        write_only=True,
        required=True,
    )
    location = serializers.JSONField(
        write_only=True,
        required=False,
        default=dict  # Default to an empty dict
    )
    additional = serializers.JSONField(
        write_only=True,
        required=False,
        default=dict  # Default to an empty dict
    )
    integration = serializers.PrimaryKeyRelatedField(
        write_only=True,
        required=False,
        queryset=Integration.objects.all()
    )

    class Meta:
        list_serializer_class = TextMessageBulkCreateSerializer

    def create(self, validated_data):
        user = self.context["request"].user
        created_by = user if user and not user.is_anonymous else None
        # Don't save to teh DB if it's a bulk create
        instance = GundiTrace(
            # We save only IDs, no sensitive data is saved
            data_provider=validated_data.get("integration"),
            object_type=StreamPrefixEnum.text_message.value,
            created_by=created_by
            # Other fields are filled in later by the routing services
        )
        # Save if it's a single object create request
        if isinstance(self._kwargs["data"], dict):
            instance.save()
            send_text_messages_to_routing(
                text_messages=[validated_data],
                gundi_ids=[str(instance.object_id)]
            )
        return instance

    def update(self, instance, validated_data):
        pass  # ToDo: Implement if we decide to support updating messages

    def validate(self, data):
        data = super().validate(data)
        # Get or create sources as they are discovered
        source, created = Source.objects.get_or_create(
            integration=data["integration"],
            external_id=data.get("source", DEFAULT_SOURCE_EXTERNAL_ID),
            defaults={
                "name": data.get("source_name", "")
            }
        )
        data["source"] = source
        return data

    def validate_location(self, value):
        # If provided, location must contain latitude and longitude with valid values
        if not value:
            return value
        if "latitude" not in value or "longitude" not in value:
            raise drf_exceptions.ValidationError(detail=f"'location' requires 'latitude' and 'longitude'.")
        if not are_valid_coordinates(value["latitude"], value["longitude"]):
            raise drf_exceptions.ValidationError(detail=f"'location' requires valid 'latitude' and 'longitude' coordinates.")
        return value

    def to_internal_value(self, data):
        # Support alias device_ids for recipients, for backwards compatibility
        if "device_ids" in data:
            data["recipients"] = data.pop("device_ids")
        # Support alias created_at for recorded_at, for backwards compatibility
        if "created_at" in data:
            data["recorded_at"] = data.pop("created_at")
        # Proceed with default validation
        return super().to_internal_value(data)


class GundiTraceRetrieveSerializer(serializers.Serializer):
    object_id = serializers.UUIDField(read_only=True)
    object_type = serializers.CharField(read_only=True)
    related_to = serializers.UUIDField(read_only=True)
    data_provider = serializers.PrimaryKeyRelatedField(
        read_only=True,
    )
    destination = serializers.PrimaryKeyRelatedField(
        read_only=True,
    )
    delivered_at = serializers.DateTimeField(read_only=True)
    last_update_delivered_at = serializers.DateTimeField(read_only=True)
    external_id = serializers.CharField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True, source="object_updated_at")
    is_duplicate = serializers.BooleanField(read_only=True)
    has_error = serializers.BooleanField(read_only=True)
    # A discard is deliberate (a routing rule), not an error: the timestamp is
    # the flag, so staff can tell "dropped" from "still in flight".
    discarded_at = serializers.DateTimeField(read_only=True)
    discard_reason = serializers.CharField(read_only=True)


class ActivityLogBaseSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    log_level = serializers.IntegerField(read_only=True)
    log_type = serializers.CharField(read_only=True)
    origin = serializers.CharField(read_only=True)
    integration = IntegrationSummarySerializer(read_only=True)
    value = serializers.CharField(read_only=True)
    title = serializers.CharField(read_only=True)
    created_by = UserDetailsRetrieveSerializer(read_only=True)
    is_reversible = serializers.BooleanField(read_only=True)
    revert_data = serializers.JSONField(read_only=True)


class ActivityLogDetailsSerializer(ActivityLogBaseSerializer):
    details = serializers.JSONField(read_only=True)


class ActionTriggerSerializer(serializers.Serializer):
    run_in_background = serializers.BooleanField(required=False, default=False)
    config_overrides = serializers.JSONField(required=False)
    # How the run was initiated. This endpoint is an explicit, operator-driven
    # invocation, so it defaults to "manual" — the action runner keeps strict
    # error behavior (4xx) for manual runs and skips quietly for "auto"
    # (scheduled) runs. See GUNDI-5400.
    triggered_by = serializers.ChoiceField(
        choices=["auto", "manual"], required=False, default="manual"
    )


class _DraftActionConfigSerializer(serializers.Serializer):
    action_value = serializers.SlugField()
    # DictField (not JSONField) so a string/list/number for `data` fails here
    # as a 400 with the field name, rather than leaking through to the runner
    # and coming back as a 502 "Action runner unreachable" from raise_for_status.
    data = serializers.DictField()


class TypeActionExecuteSerializer(serializers.Serializer):
    # `owner` scopes authz — the caller must be a member of that organization.
    owner = serializers.UUIDField()
    base_url = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    configurations = _DraftActionConfigSerializer(many=True, default=list)
    config_overrides = serializers.DictField(required=False, default=dict)


class UserAgreementSerializer(serializers.ModelSerializer):
    user = serializers.HiddenField(default=serializers.CurrentUserDefault())
    eula = serializers.HiddenField(default=EULA.objects.get_active_eula)
    accept = serializers.BooleanField(read_only=True)
    date_accepted = serializers.DateTimeField(read_only=True)

    class Meta:
        model = UserAgreement
        fields = (
            "user",
            "eula",
            "accept",
            "date_accepted",
        )

    def get_unique_together_validators(self):
        # Overriden to disable unique together check as it's handled in the create method
        return []

    def create(self, validated_data):
        # Creates the user agreement in a idempotent way
        agreement, created = UserAgreement.objects.update_or_create(
            user=validated_data["user"],
            eula=validated_data["eula"],
            defaults={"accept": True}
        )
        return agreement


class EULARetrieveSerializer(serializers.ModelSerializer):
    accepted = serializers.SerializerMethodField()

    class Meta:
        model = EULA
        fields = (
            "version",
            "eula_url",
            "accepted"
        )

    def get_accepted(self, obj):
        try:
            user = self.context["request"].user
            agreement = UserAgreement.objects.get(user=user, eula=EULA.objects.get_active_eula())
        except UserAgreement.DoesNotExist as e:
            return False
        else:
            return agreement.accept


def are_valid_coordinates(latitude: float, longitude: float) -> bool:
    """
    Validates if the given latitude and longitude coordinates are within valid ranges.

    Args:
        latitude (float): Latitude value in degrees (-90 to 90)
        longitude (float): Longitude value in degrees (-180 to 180)

    Returns:
        bool: True if coordinates are valid, False otherwise
    """
    try:
        lat = float(latitude)
        lon = float(longitude)
        if (-90 <= lat <= 90) and (-180 <= lon <= 180):
            return True
        return False
    except (ValueError, TypeError):
        return False
