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

import http.client
import json
import urllib.parse
import uuid as sys_uuid

from gcl_iam import controllers as iam_controllers
from gcl_iam import exceptions as iam_exc
from oslo_config import cfg
from restalchemy.api import actions, constants
from restalchemy.api import controllers as ra_controllers
from restalchemy.api import field_permissions as field_p
from restalchemy.api import resources as ra_resources

from exordos_mail.controlplane.dm import models


class MailController(ra_controllers.RoutesListController):
    """Controller for /v1/types/mail/ endpoint"""

    __TARGET_PATH__ = "/v1/types/mail/"


class MailVersionController(
    iam_controllers.PolicyBasedWithoutProjectController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_mail"
    __policy_name__ = "mail_version"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.MailVersion,
        convert_underscore=False,
        process_filters=True,
    )


class MailInstanceController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_mail"
    __policy_name__ = "mail_instance"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.MailInstance,
        convert_underscore=False,
        process_filters=True,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "endpoints": {constants.ALL: field_p.Permissions.RO},
                "ipsv4": {constants.ALL: field_p.Permissions.RO},
                "dkim_public_key": {constants.ALL: field_p.Permissions.RO},
                "dkim_selector": {constants.ALL: field_p.Permissions.RO},
                "domain": {
                    constants.ALL: field_p.Permissions.RO,
                    constants.CREATE: field_p.Permissions.RW,
                },
            },
        ),
    )


class MailAccountController(
    iam_controllers.NestedPolicyBasedController,
    ra_controllers.BaseNestedResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_mail"
    __policy_name__ = "account"
    __pr_name__ = "instance"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.MailAccount,
        convert_underscore=False,
        process_filters=True,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "username": {
                    constants.ALL: field_p.Permissions.RO,
                    constants.CREATE: field_p.Permissions.RW,
                },
                "password": {
                    constants.ALL: field_p.Permissions.HIDDEN,
                    constants.CREATE: field_p.Permissions.RW,
                    constants.UPDATE: field_p.Permissions.RW,
                },
                "password_hash": {
                    constants.ALL: field_p.Permissions.HIDDEN,
                },
            },
        ),
    )


class MailboxController(
    iam_controllers.NestedPolicyBasedController,
    ra_controllers.BaseNestedResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_mail"
    __policy_name__ = "mailbox"
    __pr_name__ = "instance"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.Mailbox,
        convert_underscore=False,
        process_filters=True,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "address": {constants.ALL: field_p.Permissions.RO},
                "status": {constants.ALL: field_p.Permissions.RO},
                "password_hash": {constants.ALL: field_p.Permissions.HIDDEN},
                "local_part": {
                    constants.ALL: field_p.Permissions.RO,
                    constants.CREATE: field_p.Permissions.RW,
                },
                "password": {
                    constants.ALL: field_p.Permissions.HIDDEN,
                    constants.CREATE: field_p.Permissions.RW,
                    constants.UPDATE: field_p.Permissions.RW,
                },
            },
        ),
    )

    @actions.post
    def transfer(
        self, resource, owner_user_uuid=None, password=None, keep_password=False
    ):
        self._enforce("transfer")
        self._force_project_id(resource.project_id)
        try:
            owner = sys_uuid.UUID(str(owner_user_uuid))
        except ValueError as exc:
            raise models.MailValidationError(
                reason="A new owner UUID is required"
            ) from exc
        _require_project_member(
            self.request.headers["Authorization"], resource.project_id, owner
        )
        mailbox = resource.transfer(owner, password, keep_password)
        return {
            "owner_user_uuid": str(mailbox.owner_user_uuid),
            "status": mailbox.status,
            "warning": (
                "Password retained. Anyone with the previous password can still log in."
                if keep_password
                else "The old password works until the agent applies this change. Existing sessions may remain open."
            ),
        }


def _require_project_member(authorization, project_id, user_id):
    """Check a direct Core project role using the caller's existing IAM authority."""
    endpoint = urllib.parse.urlsplit(cfg.CONF.iam.iam_endpoint)
    base, separator, _ = endpoint.path.partition("/clients/")
    if (
        not separator
        or endpoint.scheme not in ("http", "https")
        or not endpoint.hostname
    ):
        raise iam_exc.Forbidden()
    user = f"/v1/iam/users/{user_id}"
    project = f"/v1/iam/projects/{project_id}"
    query = urllib.parse.urlencode({"user": user, "project": project})
    # Same IAM host as introspection. Never follow redirects with the token.
    transport = (
        http.client.HTTPSConnection
        if endpoint.scheme == "https"
        else http.client.HTTPConnection
    )
    connection = transport(endpoint.hostname, endpoint.port, timeout=5)
    try:
        connection.request(
            "GET",
            f"{base}/role_bindings/?{query}",
            headers={"Authorization": authorization, "Accept": "application/json"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise iam_exc.Forbidden()
        bindings = json.load(response)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise iam_exc.Forbidden() from exc
    finally:
        connection.close()
    if not isinstance(bindings, list) or not any(
        isinstance(row, dict)
        and row.get("user") == user
        and row.get("project") == project
        for row in bindings
    ):
        raise iam_exc.Forbidden()
