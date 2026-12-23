#    Copyright 2026 Genesis Corporation.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import logging
import shlex
import typing as tp
import uuid as sys_uuid

from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.agents.universal.drivers import core as core_drivers
from gcl_sdk.infra import constants as sdk_c
from gcl_sdk.infra.dm import models as sdk_models
from gcl_sdk.infra.services import builder
from restalchemy.dm import filters as dm_filters

from exordos_mail import constants
from exordos_mail.controlplane.infra.dm import models

LOG = logging.getLogger(__name__)
NODE_KIND = sdk_models.Node.get_resource_kind()
NODE_SET_KIND = sdk_models.NodeSet.get_resource_kind()
CONFIG_KIND = sdk_models.Config.get_resource_kind()


MAIL_CONF_TEMPLATE = """\
# Mail node environment configuration
# Managed by Exordos mail control plane — do not edit manually
MAIL_DOMAIN={domain}
MAIL_MODE={mode}
"""


class CoreInfraBuilder(builder.CoreInfraBuilder):
    def __init__(
        self,
        core_username: str,
        core_password: str,
        core_api_base_url: str,
        project_id: sys_uuid.UUID,
        instance_model: type[models.MailInstance] = models.MailInstance,
    ):
        super().__init__(instance_model)
        self._project_id = project_id
        self.core_driver = core_drivers.RestCoreCapabilityDriver(
            username=core_username,
            password=core_password,
            user_api_base_url=core_api_base_url,
            project_id=self._project_id,
            use_project_scope=True,
            node_set="/v1/compute/sets/",
            config="/v1/config/configs/",
        )
        self._cclient = self.core_driver._client._client

    def create_infra(
        self, instance: models.MailInstance
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        return self.actualize_infra(instance, builder.InfraCollection(infra_objects=()))

    def actualize_infra(
        self,
        instance: models.MailInstance,
        infra: builder.InfraCollection,
    ) -> tp.Collection[ua_models.TargetResourceKindAwareMixin]:
        nodeset_target = None
        nodeset_actual = None

        for target, actual in infra.infra_objects:
            if target.get_resource_kind() == NODE_SET_KIND:
                nodeset_target = target
                nodeset_actual = actual

        # Bootstrap: no NodeSet target yet — create it from instance spec
        if nodeset_target is None:
            for obj in instance.get_infra(self._project_id):
                if obj.get_resource_kind() == NODE_SET_KIND:
                    nodeset_target = obj
                    break
            instance.status = sdk_c.InstanceStatus.IN_PROGRESS.value
            return (nodeset_target,) if nodeset_target is not None else ()

        installed_image = next(
            disk["image"]
            for disk in nodeset_target.disk_spec.disks
            if disk.get("label") == "root"
        )
        if installed_image != instance.version.image:
            # Keep the old root and its mail configuration until the node has
            # confirmed its durable state is ready for an image replacement.
            instance.status = sdk_c.InstanceStatus.IN_PROGRESS.value
            if (
                nodeset_actual is not None
                and nodeset_actual.status == sdk_c.InstanceStatus.ERROR.value
            ):
                instance.status = sdk_c.InstanceStatus.ERROR.value
                return infra.targets()
            if nodeset_actual is None or not nodeset_actual.nodes:
                return infra.targets()
            # Do not quiesce Exim until the new login map can represent every account.
            instance.validate_smtp_accounts()
            checks = [
                instance.create_upgrade_check(sys_uuid.UUID(node), self._project_id)
                for node in nodeset_actual.nodes
            ]
            reported = {
                actual.uuid: actual.status
                for target, actual in infra.infra_objects
                if target.get_resource_kind() == CONFIG_KIND and actual is not None
            }
            if any(
                reported.get(check.uuid) == sdk_c.InstanceStatus.ERROR.value
                for check in checks
            ):
                instance.status = sdk_c.InstanceStatus.ERROR.value
            if not all(
                reported.get(check.uuid) == sdk_c.InstanceStatus.ACTIVE.value
                for check in checks
            ):
                keep = [
                    target
                    for target in infra.targets()
                    if target.get_resource_kind() != CONFIG_KIND
                    or target.path == constants.MAIL_ENV_FILE
                ]
                configured = {
                    target.target.node
                    for target in keep
                    if target.get_resource_kind() == CONFIG_KIND
                }
                for node in nodeset_actual.nodes:
                    node_uuid = sys_uuid.UUID(node)
                    if node_uuid not in configured:
                        keep.append(
                            instance._create_config(
                                node_uuid,
                                self._project_id,
                                MAIL_CONF_TEMPLATE.format(
                                    domain=shlex.quote(instance.domain),
                                    mode="smtp_only",
                                ),
                            )
                        )
                return (*keep, *checks)

        # Keep NodeSet target in sync with current instance spec
        nodeset_target.cores = instance.cpu
        nodeset_target.ram = instance.ram
        nodeset_target.disk_spec = sdk_models.SetDisksSpec(
            disks=[
                {
                    "size": models.ROOT_DISK_SIZE,
                    "image": instance.version.image,
                    "label": "root",
                },
                {
                    "size": instance.disk_size,
                    "label": "data",
                },
            ]
        )
        nodeset_target.replicas = 1

        # Actual NodeSet not yet provisioned
        if nodeset_actual is None:
            instance.status = sdk_c.InstanceStatus.IN_PROGRESS.value
            return (nodeset_target,)

        if nodeset_actual.nodes:
            instance.ipsv4 = [
                node["ipv4"]
                for node in nodeset_actual.nodes.values()
                if node.get("ipv4")
            ]

        # Sync private keys for DP nodes into local DB
        node_keys = self._cclient.do_action(
            "/v1/compute/sets/", "get_private_keys", nodeset_actual.uuid
        )
        for u, v in node_keys.items():
            if nkey := ua_models.NodeEncryptionKey.objects.get_one_or_none(
                filters={"uuid": dm_filters.EQ(u)}
            ):
                nkey.private_key = v
                nkey.update()
            else:
                nkey = ua_models.NodeEncryptionKey(uuid=sys_uuid.UUID(u), private_key=v)
                nkey.insert()

        # Mail is single-node; generate config for each provisioned node
        new_configs = []
        for node_uuid_str in nodeset_actual.nodes:
            content = MAIL_CONF_TEMPLATE.format(
                domain=shlex.quote(instance.domain), mode=instance.mode
            )
            config = instance._create_config(
                sys_uuid.UUID(node_uuid_str), self._project_id, content
            )
            new_configs.append(config)

        try:
            node_status = sdk_c.InstanceStatus(nodeset_actual.status)
        except ValueError:
            node_status = sdk_c.InstanceStatus.IN_PROGRESS
        if node_status != sdk_c.InstanceStatus.ACTIVE:
            instance.status = node_status.value
        if instance.ipsv4:
            instance.endpoints = instance.get_service_endpoints()

        return (nodeset_target, *new_configs)

    def pre_delete_instance_resource(self, resource):
        target_resources = ua_models.TargetResource.objects.get_all(
            filters={
                "master": dm_filters.EQ(resource.uuid),
                "kind": dm_filters.EQ(NODE_SET_KIND),
            },
        )
        actual_resources = ua_models.Resource.objects.get_all(
            filters={
                "uuid": dm_filters.In(r.uuid for r in target_resources),
                "kind": dm_filters.EQ(NODE_SET_KIND),
            },
        )

        for ns in actual_resources:
            for key in ua_models.NodeEncryptionKey.objects.get_all(
                filters={"uuid": dm_filters.In(ns.value["nodes"].keys())}
            ):
                key.delete()
