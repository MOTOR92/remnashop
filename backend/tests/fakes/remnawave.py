import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

import httpx
from remnapy import RemnawaveSDK

FakeUserStore = dict[int, dict[str, Any]]
FakeHwidStore = dict[int, list[dict[str, Any]]]

# the panel's contract refuses null in these (UpdateUserCommand/CreateUserCommand)
_NOT_NULLABLE: tuple[str, ...] = (
    "status",
    "expireAt",
    "trafficLimitBytes",
    "trafficLimitStrategy",
    "activeInternalSquads",
)


def _refused(body: dict[str, Any], *, update: bool) -> Optional[httpx.Response]:
    nulls = [name for name in _NOT_NULLABLE if name in body and body[name] is None]
    if nulls:
        return httpx.Response(400, json={"message": f"fake panel: null in {nulls}"})
    if update and "expireAt" in body:
        expire_at = datetime.fromisoformat(body["expireAt"].replace("Z", "+00:00"))
        if expire_at <= datetime.now(timezone.utc):
            return httpx.Response(400, json={"message": "Expiration date cannot be in the past"})
    return None


def _user_payload(
    *,
    user_id: int,
    username: str,
    expire_at: datetime,
    traffic_limit_bytes: int = 0,
    traffic_limit_strategy: str = "NO_RESET",
    hwid_device_limit: int = 0,
    active_internal_squads: Optional[list[str]] = None,
    external_squad_uuid: Optional[str] = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "id": user_id,
        "shortUuid": uuid4().hex[:8],
        "username": username,
        "status": "ACTIVE",
        "trafficLimitBytes": traffic_limit_bytes,
        "trafficLimitStrategy": traffic_limit_strategy,
        "expireAt": expire_at.isoformat(),
        "telegramId": None,
        "email": None,
        "description": None,
        "tag": None,
        "hwidDeviceLimit": hwid_device_limit,
        "externalSquadUuid": external_squad_uuid,
        "trojanPassword": uuid4().hex,
        "vlessUuid": str(uuid4()),
        "ssPassword": uuid4().hex,
        "lastTriggeredThreshold": 0,
        "subRevokedAt": None,
        "lastTrafficResetAt": None,
        "createdAt": now.isoformat(),
        "updatedAt": now.isoformat(),
        "subscriptionUrl": f"https://fake-panel.test/sub/{username}",
        "activeInternalSquads": [
            {"uuid": squad, "name": "fake-squad"} for squad in (active_internal_squads or [])
        ],
        "userTraffic": {
            "usedTrafficBytes": 0,
            "lifetimeUsedTrafficBytes": 0,
            "onlineAt": None,
            "firstConnectedAt": None,
            "lastConnectedNodeUuid": None,
        },
    }


def _handle_create_user(
    request: httpx.Request, store: FakeUserStore, next_id: dict[str, int]
) -> httpx.Response:
    body = json.loads(request.content)
    if (refused := _refused(body, update=False)) is not None:
        return refused
    user_id = next_id["value"]
    next_id["value"] += 1
    expire_at = datetime.fromisoformat(body["expireAt"].replace("Z", "+00:00"))
    payload = _user_payload(
        user_id=user_id,
        username=body["username"],
        expire_at=expire_at,
        traffic_limit_bytes=body.get("trafficLimitBytes") or 0,
        traffic_limit_strategy=body.get("trafficLimitStrategy") or "NO_RESET",
        hwid_device_limit=body.get("hwidDeviceLimit") or 0,
        active_internal_squads=body.get("activeInternalSquads"),
        external_squad_uuid=body.get("externalSquadUuid"),
    )
    payload["status"] = body.get("status") or "ACTIVE"
    payload["telegramId"] = body.get("telegramId")
    payload["email"] = body.get("email")
    payload["tag"] = body.get("tag")
    store[user_id] = payload
    return httpx.Response(201, json={"response": payload})


def _handle_update_user(request: httpx.Request, store: FakeUserStore) -> httpx.Response:
    body = json.loads(request.content)
    if (refused := _refused(body, update=True)) is not None:
        return refused
    payload = store.get(body["id"])
    if payload is None:
        return httpx.Response(
            404, json={"message": f"user {body['id']} not found", "errorCode": "A025"}
        )
    for field in (
        "trafficLimitBytes",
        "hwidDeviceLimit",
        "tag",
        "telegramId",
        "email",
        "externalSquadUuid",
    ):
        if field in body:
            payload[field] = body[field]
    if body.get("trafficLimitStrategy") is not None:
        payload["trafficLimitStrategy"] = body["trafficLimitStrategy"]
    if body.get("activeInternalSquads") is not None:
        payload["activeInternalSquads"] = [
            {"uuid": squad, "name": "fake-squad"} for squad in body["activeInternalSquads"]
        ]
    if body.get("status") is not None:
        payload["status"] = body["status"]
    if body.get("expireAt") is not None:
        payload["expireAt"] = body["expireAt"]
        expire_at = datetime.fromisoformat(body["expireAt"].replace("Z", "+00:00"))
        if payload["status"] in ("ACTIVE", "EXPIRED"):
            payload["status"] = "EXPIRED" if expire_at <= datetime.now(timezone.utc) else "ACTIVE"
    payload["updatedAt"] = datetime.now(timezone.utc).isoformat()
    return httpx.Response(200, json={"response": payload})


def _handle_extend_user(path: str, request: httpx.Request, store: FakeUserStore) -> httpx.Response:
    user_id = int(path.split("/")[-3])
    body = json.loads(request.content)
    payload = store[user_id]
    current_expire = datetime.fromisoformat(payload["expireAt"])
    payload["expireAt"] = (current_expire + timedelta(days=body["days"])).isoformat()
    # as the panel's extend: EXPIRED comes back, DISABLED and LIMITED stay
    if payload["status"] == "EXPIRED":
        payload["status"] = "ACTIVE"
    payload["updatedAt"] = datetime.now(timezone.utc).isoformat()
    return httpx.Response(200, json={"response": payload})


def _handle_get_user(path: str, store: FakeUserStore) -> httpx.Response:
    user_id = int(path.rsplit("/", 1)[-1])
    if user_id not in store:
        return httpx.Response(404, json={"message": f"user {user_id} not found"})
    return httpx.Response(200, json={"response": store[user_id]})


def _handle_delete_user(path: str, store: FakeUserStore) -> httpx.Response:
    user_id = int(path.rsplit("/", 1)[-1])
    payload = store.pop(user_id, None)
    if payload is None:
        return httpx.Response(404, json={"message": f"user {user_id} not found"})
    return httpx.Response(200, json={"response": payload})


def _handle_disable_user(path: str, store: FakeUserStore) -> httpx.Response:
    user_id = int(path.split("/")[-3])
    payload = store.get(user_id)
    if payload is None:
        return httpx.Response(
            404, json={"message": f"user {user_id} not found", "errorCode": "A025"}
        )
    payload["status"] = "DISABLED"
    payload["updatedAt"] = datetime.now(timezone.utc).isoformat()
    return httpx.Response(200, json={"response": payload})


def _handle_enable_user(path: str, store: FakeUserStore) -> httpx.Response:
    user_id = int(path.split("/")[-3])
    payload = store.get(user_id)
    if payload is None:
        return httpx.Response(404, json={"message": f"user {user_id} not found"})
    # as the panel's enableUser: ACTIVE even past the expiry, its own cron expires it later
    payload["status"] = "ACTIVE"
    payload["updatedAt"] = datetime.now(timezone.utc).isoformat()
    return httpx.Response(200, json={"response": payload})


def _handle_reset_traffic(path: str, store: FakeUserStore) -> httpx.Response:
    user_id = int(path.split("/")[-3])
    payload = store.get(user_id)
    if payload is None:
        return httpx.Response(404, json={"message": f"user {user_id} not found"})
    payload["userTraffic"]["usedTrafficBytes"] = 0
    # as the panel's resetUserTraffic: a reset lifts LIMITED
    if payload["status"] == "LIMITED":
        payload["status"] = "ACTIVE"
    payload["lastTrafficResetAt"] = datetime.now(timezone.utc).isoformat()
    return httpx.Response(200, json={"response": payload})


def _handle_get_hwid_devices(path: str, devices: FakeHwidStore) -> httpx.Response:
    user_id = int(path.rsplit("/", 1)[-1])
    user_devices = devices.get(user_id, [])
    return httpx.Response(
        200, json={"response": {"total": len(user_devices), "devices": user_devices}}
    )


def _handle_delete_hwid_device(request: httpx.Request, devices: FakeHwidStore) -> httpx.Response:
    body = json.loads(request.content)
    user_id = body["userId"]
    hwid = body["hwid"]
    remaining = [d for d in devices.get(user_id, []) if d["hwid"] != hwid]
    devices[user_id] = remaining
    return httpx.Response(200, json={"response": {"total": len(remaining), "devices": remaining}})


def _handle_delete_all_hwid_devices(
    request: httpx.Request, devices: FakeHwidStore
) -> httpx.Response:
    body = json.loads(request.content)
    user_id = body["userId"]
    devices[user_id] = []
    return httpx.Response(200, json={"response": {"total": 0, "devices": []}})


def _handle_revoke_subscription(path: str, store: FakeUserStore) -> httpx.Response:
    user_id = int(path.split("/")[-3])
    payload = store.get(user_id)
    if payload is None:
        return httpx.Response(404, json={"message": f"user {user_id} not found"})
    payload["shortUuid"] = uuid4().hex[:8]
    payload["subscriptionUrl"] = (
        f"https://fake-panel.test/sub/{payload['username']}-{payload['shortUuid']}"
    )
    payload["updatedAt"] = datetime.now(timezone.utc).isoformat()
    return httpx.Response(200, json={"response": payload})


def _handle_drop_connections(request: httpx.Request, store: FakeUserStore) -> httpx.Response:
    body = json.loads(request.content)
    for user_id in body["dropBy"]["userIds"]:
        payload = store.get(user_id)
        if payload is not None:
            payload["droppedConnections"] = payload.get("droppedConnections", 0) + 1
    return httpx.Response(200, json={"response": {"eventSent": True}})


def _handle_users_stream(request: httpx.Request, store: FakeUserStore) -> httpx.Response:
    size = int(request.url.params.get("size", 1000))
    start = int(request.url.params.get("cursor", 0))
    telegram_id = request.url.params.get("telegramId")
    email = request.url.params.get("email")
    ids = sorted(
        user_id
        for user_id, user in store.items()
        if (telegram_id is None or str(user.get("telegramId")) == telegram_id)
        and (email is None or user.get("email") == email)
    )
    page = ids[start : start + size]
    has_more = start + size < len(ids)
    return httpx.Response(
        200,
        json={
            "response": {
                "users": [store[user_id] for user_id in page],
                "nextCursor": str(start + size) if has_more else None,
                "hasMore": has_more,
            }
        },
    )


def _handle_resolve_user(request: httpx.Request, store: FakeUserStore) -> httpx.Response:
    body = json.loads(request.content)
    for user in store.values():
        if (
            body.get("id") == user["id"]
            or body.get("username") == user["username"]
            or body.get("shortUuid") == user["shortUuid"]
        ):
            payload = {key: user[key] for key in ("id", "username", "shortUuid")}
            return httpx.Response(200, json={"response": payload})
    return httpx.Response(404, json={"message": "User not found", "errorCode": "A063"})


def _route_user_lookups(
    request: httpx.Request, path: str, store: FakeUserStore
) -> Optional[httpx.Response]:
    if path == "/api/users/stream" and request.method == "GET":
        return _handle_users_stream(request, store)
    if path == "/api/users/resolve" and request.method == "POST":
        return _handle_resolve_user(request, store)
    return None


def _route_users(
    request: httpx.Request, path: str, store: FakeUserStore, next_id: dict[str, int]
) -> Optional[httpx.Response]:
    if path == "/api/users" and request.method == "POST":
        return _handle_create_user(request, store, next_id)
    if path == "/api/users" and request.method == "PATCH":
        return _handle_update_user(request, store)
    if path.endswith("/actions/extend") and request.method == "POST":
        return _handle_extend_user(path, request, store)
    if path.endswith("/actions/disable") and request.method == "POST":
        return _handle_disable_user(path, store)
    if path.endswith("/actions/enable") and request.method == "POST":
        return _handle_enable_user(path, store)
    if path.endswith("/actions/reset-traffic") and request.method == "POST":
        return _handle_reset_traffic(path, store)
    if path.endswith("/actions/revoke") and request.method == "POST":
        return _handle_revoke_subscription(path, store)
    if path.startswith("/api/users/") and request.method == "GET":
        return _handle_get_user(path, store)
    if path.startswith("/api/users/") and request.method == "DELETE":
        return _handle_delete_user(path, store)
    return None


def _route_hwid(
    request: httpx.Request, path: str, hwid_store: FakeHwidStore
) -> Optional[httpx.Response]:
    if path == "/api/hwid/devices/delete" and request.method == "POST":
        return _handle_delete_hwid_device(request, hwid_store)
    if path == "/api/hwid/devices/delete-all" and request.method == "POST":
        return _handle_delete_all_hwid_devices(request, hwid_store)
    if path.startswith("/api/hwid/devices/") and request.method == "GET":
        return _handle_get_hwid_devices(path, hwid_store)
    return None


def _config_payload(uuid: str, name: str, config: Any, position: int) -> dict[str, Any]:
    return {"uuid": uuid, "viewPosition": position, "tags": [], "name": name, "config": config}


def _clone_config(request: httpx.Request, configs: dict[str, dict[str, Any]]) -> httpx.Response:
    source = configs.get(json.loads(request.content)["cloneFromUuid"])
    if source is None:
        return httpx.Response(404, json={"message": "config not found"})
    uuid = str(uuid4())
    row = {"name": f"{source['name']} (copy)", "config": json.loads(json.dumps(source["config"]))}
    configs[uuid] = row
    payload = _config_payload(uuid, row["name"], row["config"], len(configs))
    return httpx.Response(201, json={"response": payload})


def _update_config(request: httpx.Request, configs: dict[str, dict[str, Any]]) -> httpx.Response:
    body = json.loads(request.content)
    row = configs.get(body["uuid"])
    if row is None:
        return httpx.Response(404, json={"message": "config not found"})
    for field in ("name", "config"):
        if body.get(field) is not None:
            row[field] = body[field]
    payload = _config_payload(body["uuid"], row["name"], row["config"], 0)
    return httpx.Response(200, json={"response": payload})


def _get_config(uuid: str, configs: dict[str, dict[str, Any]]) -> httpx.Response:
    row = configs.get(uuid)
    if row is None:
        return httpx.Response(404, json={"message": "config not found"})
    return httpx.Response(
        200, json={"response": _config_payload(uuid, row["name"], row["config"], 0)}
    )


def _route_subpage_configs(
    request: httpx.Request, path: str, configs: dict[str, dict[str, Any]]
) -> Optional[httpx.Response]:
    if not path.startswith("/api/subscription-page-configs"):
        return None
    if path == "/api/subscription-page-configs" and request.method == "GET":
        items = [
            _config_payload(uuid, row["name"], row["config"], position)
            for position, (uuid, row) in enumerate(configs.items())
        ]
        return httpx.Response(200, json={"response": {"total": len(items), "configs": items}})
    if path.endswith("/actions/clone") and request.method == "POST":
        return _clone_config(request, configs)
    if path == "/api/subscription-page-configs" and request.method == "PATCH":
        return _update_config(request, configs)
    if request.method == "GET":
        return _get_config(path.rsplit("/", 1)[-1], configs)
    if request.method == "DELETE":
        configs.pop(path.rsplit("/", 1)[-1], None)
        return httpx.Response(200, json={"response": {"isDeleted": True}})
    return None


def _external_squads_response(squads: list[dict[str, Any]]) -> httpx.Response:
    now = datetime.now(timezone.utc).isoformat()
    items = [
        {
            "uuid": squad["uuid"],
            "viewPosition": position,
            "name": squad.get("name", "fake-external"),
            "info": {"membersCount": 0},
            "templates": [],
            "subpageConfigUuid": squad.get("subpageConfigUuid"),
            "createdAt": now,
            "updatedAt": now,
        }
        for position, squad in enumerate(squads)
    ]
    return httpx.Response(200, json={"response": {"total": len(items), "externalSquads": items}})


def _route_panel_pages(
    request: httpx.Request,
    path: str,
    configs: dict[str, dict[str, Any]],
    squads: list[dict[str, Any]],
) -> Optional[httpx.Response]:
    if path == "/api/external-squads" and request.method == "GET":
        return _external_squads_response(squads)
    return _route_subpage_configs(request, path, configs)


def make_fake_remnawave_transport(
    store: Optional[FakeUserStore] = None,
    hwid_store: Optional[FakeHwidStore] = None,
    panel_version: str = "3.0.0",
    subpage_configs: Optional[dict[str, dict[str, Any]]] = None,
    external_squads: Optional[list[dict[str, Any]]] = None,
) -> tuple[httpx.MockTransport, FakeUserStore, FakeHwidStore]:
    """Fakes the /users, /hwid/devices, /connections/drop, /subscription-page-configs (uuid ->
    {name, config}) and /external-squads ({uuid, subpageConfigUuid}) endpoints. Any other path
    404s, so a usecase reaching for an unknown endpoint fails loudly."""

    if store is None:
        store = {}
    if hwid_store is None:
        hwid_store = {}
    subpage_configs = subpage_configs if subpage_configs is not None else {}
    external_squads = external_squads if external_squads is not None else []
    next_id = {"value": 1000}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if (
            response := _route_panel_pages(request, path, subpage_configs, external_squads)
        ) is not None:
            return response
        if path == "/api/connections/drop" and request.method == "POST":
            return _handle_drop_connections(request, store)
        if (response := _route_user_lookups(request, path, store)) is not None:
            return response
        if path.endswith("/subscription-request-history") and request.method == "GET":
            return httpx.Response(200, json={"response": {"total": 0, "records": []}})
        if path == "/api/system/metadata" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "response": {
                        "version": panel_version,
                        "build": {"time": "2026-01-01T00:00:00Z", "number": "1"},
                        "git": {
                            "backend": {"commitSha": "x", "branch": "main", "commitUrl": "x"},
                            "frontend": {"commitSha": "x", "commitUrl": "x"},
                        },
                    }
                },
            )
        response = _route_users(request, path, store, next_id) or _route_hwid(
            request, path, hwid_store
        )
        if response is not None:
            return response
        return httpx.Response(404, json={"error": f"fake transport: no handler for {path}"})

    return httpx.MockTransport(handler), store, hwid_store


def unused_sdk() -> RemnawaveSDK:
    """For a use case whose test never reaches the panel."""
    return RemnawaveSDK(client=httpx.AsyncClient(base_url="http://unused"))
