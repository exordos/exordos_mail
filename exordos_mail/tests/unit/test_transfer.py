# SPDX-License-Identifier: Apache-2.0
import io
import json
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gcl_iam import enforcers, exceptions
from passlib.hash import sha512_crypt

from exordos_mail.controlplane.api import controllers, routes
from exordos_mail.controlplane.dm import models


@pytest.fixture
def transfer_case(monkeypatch):
    project, owner, recipient = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    parent = models.MailInstance(
        uuid=uuid.uuid4(),
        project_id=project,
        domain="example.org",
        mode="mailbox",
        name="mail",
        cpu=2,
        ram=1024,
        disk_size=10,
        version=models.MailVersion(
            uuid=uuid.uuid4(), name="test", image="img", supports_mailbox=True
        ),
    )
    fields = {
        "uuid": uuid.uuid4(),
        "project_id": project,
        "instance": parent,
        "owner_user_uuid": owner,
        "local_part": "alice",
        "aliases": ["sales"],
        "address": "alice@example.org",
        "active": True,
        "status": "ACTIVE",
        "password_hash": sha512_crypt.hash("old"),
    }
    current = models.Mailbox.restore(**fields)
    resource = models.Mailbox.restore(**fields)
    monkeypatch.setattr(
        models.MailInstance, "objects", SimpleNamespace(get_one=lambda **kw: parent)
    )
    monkeypatch.setattr(
        models.MailInstance, "get_mailboxes", lambda *a, **kw: [current]
    )
    monkeypatch.setattr(models.MailInstance, "get_accounts", lambda *a, **kw: [])
    monkeypatch.setattr(models.MailInstance, "update", Mock())
    monkeypatch.setattr(
        models.Mailbox,
        "_get_engine",
        lambda _: SimpleNamespace(session_manager=lambda **kw: nullcontext()),
    )
    monkeypatch.setattr(models.orm.SQLStorableMixin, "update", Mock())

    ctrl = object.__new__(controllers.MailboxController)
    ctrl._ctx_project_id = project
    ctrl._enforcer = enforcers.Enforcer(["exordos_mail.mailbox.transfer"])
    ctrl._req = SimpleNamespace(
        headers={"Authorization": "Bearer test"}, api_context=Mock()
    )
    ctrl._pagination_limit = 0
    monkeypatch.setattr(
        controllers,
        "cfg",
        SimpleNamespace(
            CONF=SimpleNamespace(
                iam=SimpleNamespace(
                    iam_endpoint="https://core.test/v1/iam/clients/default"
                )
            )
        ),
    )
    client = Mock()
    monkeypatch.setattr(
        controllers.http.client, "HTTPSConnection", Mock(return_value=client)
    )
    response = io.BytesIO(
        json.dumps(
            [
                {
                    "user": f"/v1/iam/users/{recipient}",
                    "project": f"/v1/iam/projects/{project}",
                }
            ]
        ).encode()
    )
    response.status = 200
    client.getresponse.return_value = response

    def transfer(**kwargs):
        assert routes.MailboxRoute.transfer.is_invoke()
        return ctrl.transfer.do_post(
            controller=ctrl, resource=resource, owner_user_uuid=str(recipient), **kwargs
        ).json

    return ctrl, client, current, recipient, transfer


def test_transfer_requires_permission_and_scoped_token(transfer_case):
    ctrl, client, _row, _, transfer = transfer_case
    ctrl._enforcer = enforcers.Enforcer(["exordos_mail.mailbox.update"])
    with pytest.raises(exceptions.PolicyNotAuthorized):
        transfer(keep_password=True)
    ctrl._enforcer = enforcers.Enforcer(["exordos_mail.mailbox.transfer"])
    for scope in (None, uuid.uuid4()):
        ctrl._ctx_project_id = scope
        with pytest.raises(exceptions.Forbidden):
            transfer(password="new")
    client.request.assert_not_called()
    models.orm.SQLStorableMixin.update.assert_not_called()


def test_transfer_requires_recipient_project_binding(transfer_case):
    _, client, _, _, transfer = transfer_case
    response = io.BytesIO(b"[]")
    response.status = 200
    client.getresponse.return_value = response
    with pytest.raises(exceptions.Forbidden):
        transfer(password="new")
    models.orm.SQLStorableMixin.update.assert_not_called()


@pytest.mark.parametrize(
    "opts",
    [
        {},
        {"password": "old"},
        {"keep_password": "true"},
        {"keep_password": True, "password": "new"},
    ],
)
def test_transfer_rejects_ambiguous_or_unchanged_password(transfer_case, opts):
    *_, transfer = transfer_case
    with pytest.raises(models.MailValidationError):
        transfer(**opts)
    models.orm.SQLStorableMixin.update.assert_not_called()


@pytest.mark.parametrize("keep", [True, False])
def test_transfer_preserves_mailbox_identity(transfer_case, keep):
    _, client, row, recipient, transfer = transfer_case
    old_uuid = row.uuid
    response = transfer(**({"keep_password": True} if keep else {"password": "new"}))
    assert row.uuid == old_uuid and row.owner_user_uuid == recipient
    assert row.address == "alice@example.org" and row.aliases == ["sales"]
    assert row.password is None
    assert sha512_crypt.verify("old", row.password_hash) == keep
    assert response["owner_user_uuid"] == str(recipient)
    assert response["status"] == ("ACTIVE" if keep else "IN_PROGRESS")
    assert ("can still log in" in response["warning"]) == keep
    assert "password_hash" not in response
    assert str(recipient) in client.request.call_args.args[1]
    if not keep:
        assert sha512_crypt.verify("new", row.password_hash)


def test_put_cannot_transfer_mailbox(transfer_case, monkeypatch):
    ctrl, client, row, recipient, _ = transfer_case
    ctrl._enforcer = enforcers.Enforcer(
        ["exordos_mail.mailbox.update", "exordos_mail.mailbox.read"]
    )
    fresh = models.Mailbox.restore(**{k: v.value for k, v in row.properties.items()})
    monkeypatch.setattr(ctrl, "get", lambda **kw: fresh)
    with pytest.raises(models.MailValidationError, match="owner"):
        ctrl.update(row.instance, row.uuid, owner_user_uuid=recipient)
    client.request.assert_not_called()
    models.orm.SQLStorableMixin.update.assert_not_called()
