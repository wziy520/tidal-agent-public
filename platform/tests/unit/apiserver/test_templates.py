"""T-08: template seed, versioning, schema validation and default merge."""

from __future__ import annotations

from tests.unit.apiserver.conftest import seed_tenant

ZERO_CODE = {
    "prd-structure",
    "weekly-report-merge",
    "ticket-classify",
    "contract-diff",
    "expense-precheck",
    "doc-link-audit",
}
PLATFORM_DEFAULTS = {
    "code-dev-default",
    "code-eval-default",
    "review-default",
    "doc-default",
    "data-default",
}


async def _templates(client, headers, **params):
    query = "&".join(f"{key}={value}" for key, value in params.items())
    suffix = f"?{query}" if query else ""
    return await client.get(f"/api/v1/templates{suffix}", headers=headers)


async def test_seed_is_complete_and_idempotent(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    first = await _templates(client, headers)
    assert first.status_code == 200
    names = {row["name"] for row in first.json()["data"]}
    assert names == PLATFORM_DEFAULTS | ZERO_CODE
    second = await _templates(client, headers)
    assert second.json()["meta"]["total"] == 11


async def test_template_filters(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    docs = await _templates(client, headers, task_type="doc")
    names = {row["name"] for row in docs.json()["data"]}
    assert {"doc-default", "prd-structure", "weekly-report-merge"} <= names
    assert "code-dev-default" not in names


async def test_prd_template_merges_defaults(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    listing = (await _templates(client, headers)).json()["data"]
    prd = next(row for row in listing if row["name"] == "prd-structure")
    payload = {
        "task_type": "doc",
        "title": "draft a PRD",
        "template_id": prd["id"],
        "params": {"input_uris": ["s3://tidal-artifacts/t1/notes.md"]},
    }
    response = await client.post("/api/v1/tasks", json=payload, headers=headers)
    assert response.status_code == 201
    params = response.json()["data"]["params"]
    # P0-2: the persisted params are the runtime handler contract, not the
    # platform template shape (single source of truth).
    assert params["template"] == "prd"
    assert params["sources"][0]["uri"] == "s3://tidal-artifacts/t1/notes.md"
    assert params["output_formats"] == ["md", "docx"]
    assert params["language"] == "zh"


async def test_template_est_floor_and_defaults(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    listing = (await _templates(client, headers)).json()["data"]
    code_dev = next(row for row in listing if row["name"] == "code-dev-default")
    base = {
        "task_type": "code_dev",
        "title": "template floor",
        "template_id": code_dev["id"],
        "params": {
            "repo_url": "https://github.com/e/r",
            "instruction": "fix",
        },
    }
    too_small = await client.post(
        "/api/v1/tasks",
        json={**base, "est_duration_s": 60},
        headers=headers,
    )
    assert too_small.status_code == 400
    omitted = await client.post("/api/v1/tasks", json=base, headers=headers)
    assert omitted.status_code == 201
    assert omitted.json()["data"]["est_duration_s"] == 3600


async def test_ticket_classify_zero_code_defaults(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    listing = (await _templates(client, headers)).json()["data"]
    ticket = next(row for row in listing if row["name"] == "ticket-classify")
    response = await client.post(
        "/api/v1/tasks",
        json={
            "task_type": "data",
            "title": "classify tickets",
            "template_id": ticket["id"],
            "params": {"input_uris": ["s3://tidal-artifacts/t1/tickets.csv"]},
        },
        headers=headers,
    )
    # classify is executable by the runtime data handler and the template's
    # xlsx default is honoured, so the zero-code template is submittable.
    assert response.status_code == 201, response.text
    task = await bundle.tasks.get(response.json()["data"]["id"])
    assert task is not None
    assert task.params["operations"] == ["pii_mask", "classify"]
    assert task.params["output_format"] == "xlsx"


async def test_version_publish_deactivates_old(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("admin1", "t1", role="tenant-admin")
    created = await client.post(
        "/api/v1/templates",
        json={
            "name": "versioned",
            "display_name": "Versioned",
            "task_type": "doc",
            "scope": "team",
            "params_schema": {"type": "object"},
        },
        headers=headers,
    )
    assert created.status_code == 201
    old = created.json()["data"]
    published = await client.put(
        f"/api/v1/templates/{old['id']}",
        json={
            "name": "versioned",
            "display_name": "Versioned v2",
            "task_type": "doc",
            "scope": "team",
            "params_schema": {"type": "object"},
            "est_cpu": 4.0,
        },
        headers=headers,
    )
    assert published.status_code == 200
    new = published.json()["data"]
    assert new["version"] == 2
    assert new["id"] != old["id"]
    assert new["est_cpu"] == 4.0
    listing = await _templates(client, headers, scope="team")
    active_names = [row["name"] for row in listing.json()["data"]]
    assert active_names.count("versioned") == 1
    assert listing.json()["data"][0]["version"] == 2
    stored_old = await bundle.templates.get(old["id"])
    assert stored_old.is_active is False


async def test_team_template_isolated(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await seed_tenant(bundle, "t2", "u2")
    created = await client.post(
        "/api/v1/templates",
        json={
            "name": "private-team",
            "display_name": "Private",
            "task_type": "doc",
            "scope": "team",
            "params_schema": {"type": "object"},
        },
        headers=auth("admin1", "t1", role="tenant-admin"),
    )
    template_id = created.json()["data"]["id"]
    foreign = await client.get(
        f"/api/v1/templates/{template_id}", headers=auth("u2", "t2")
    )
    assert foreign.status_code == 404
    foreign_list = await _templates(client, auth("u2", "t2"))
    assert template_id not in {row["id"] for row in foreign_list.json()["data"]}


async def test_invalid_json_schema_rejected(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = {
        "name": "bad-schema",
        "display_name": "Bad",
        "task_type": "doc",
        "scope": "team",
        "params_schema": {"type": "object", "$ref": "https://evil/schema.json"},
    }
    response = await client.post(
        "/api/v1/templates",
        json=payload,
        headers=auth("admin1", "t1", role="tenant-admin"),
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_platform_scope_requires_platform_admin(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = {
        "name": "platform-tpl",
        "display_name": "Platform",
        "task_type": "doc",
        "scope": "platform",
        "params_schema": {"type": "object"},
    }
    denied = await client.post(
        "/api/v1/templates",
        json=payload,
        headers=auth("admin1", "t1", role="tenant-admin"),
    )
    assert denied.status_code == 403
    created = await client.post(
        "/api/v1/templates",
        json=payload,
        headers=auth("root", "t1", role="platform-admin"),
    )
    assert created.status_code == 201
    assert created.json()["data"]["tenant_id"] is None


async def test_duplicate_active_name_conflict(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    payload = {
        "name": "dupe",
        "display_name": "Dupe",
        "task_type": "doc",
        "scope": "team",
        "params_schema": {"type": "object"},
    }
    headers = auth("admin1", "t1", role="tenant-admin")
    assert (await client.post("/api/v1/templates", json=payload, headers=headers)).status_code == 201
    conflict = await client.post("/api/v1/templates", json=payload, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "CONFLICT"


async def test_unknown_template_not_found(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    response = await client.get(
        "/api/v1/templates/missing", headers=auth("u1", "t1")
    )
    assert response.status_code == 404

async def test_publish_cannot_rename_template(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("admin1", "t1", role="tenant-admin")
    created = await client.post(
        "/api/v1/templates",
        json={
            "name": "stable-name",
            "display_name": "Stable",
            "task_type": "doc",
            "scope": "team",
            "params_schema": {"type": "object"},
        },
        headers=headers,
    )
    template_id = created.json()["data"]["id"]
    response = await client.put(
        f"/api/v1/templates/{template_id}",
        json={
            "name": "renamed",
            "display_name": "Stable",
            "task_type": "doc",
            "scope": "team",
            "params_schema": {"type": "object"},
        },
        headers=headers,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
