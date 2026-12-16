"""The review must always run against the latest develop, never a stale local copy."""
import pytest

from pr_reviewer.builder import SyncError, auth_header_for, sync_baseline
from pr_reviewer.config import Settings
from pr_reviewer.gitio import https_url
from conftest import git

ORDER_DTO = "src/Shop.Api/Models/OrderDto.cs"
RENAME = ('public string Status { get; set; } = "";\n    public decimal Total',
          'public string OrderStatus { get; set; } = "";\n    public decimal Total')


def test_review_sees_code_merged_to_develop_after_pr_branched(ws):
    # PR branches off develop and renames OrderDto.Status ...
    ws.change("webapi", {ORDER_DTO: ws.edit("webapi", ORDER_DTO, *RENAME)})
    # ... meanwhile a teammate merges a new screen that reads order.status.
    ws.merge_to_develop_remotely("webapp", {
        "src/app/components/order-badge/order-badge.component.ts":
            "import { Component } from '@angular/core';\nimport { OrderDto } from '../../models/order.model';\n\n"
            "@Component({ selector: 'app-order-badge', template: `<span>{{ order.status }}</span>` })\n"
            "export class OrderBadgeComponent {\n  order!: OrderDto;\n}\n"})
    assert "order-badge" not in git(ws.repo("webapp"), "ls-tree", "-r", "--name-only", "origin/develop")

    result = ws.review("webapi")

    f = next(f for f in result.findings if f.rule == "broken-reference" and "OrderDto.Status" in f.title)
    assert any("order-badge.component.ts" in e.file for e in f.evidence), "new develop code must be in the graph"
    assert "order-badge" in git(ws.repo("webapp"), "ls-tree", "-r", "--name-only", "origin/develop")


def test_fetch_failure_blocks_review(ws):
    git(ws.repo("database"), "remote", "set-url", "origin", str(ws.root / "nowhere.git"))
    with pytest.raises(SyncError) as exc:
        sync_baseline(ws.settings)
    assert "database" in str(exc.value) and "--offline" in str(exc.value)
    # Explicit opt-out still works.
    assert sync_baseline(ws.settings, offline=True).offline


def test_https_fetch_url_and_auth_headers():
    assert https_url("git@ssh.dev.azure.com:v3/acme/Shop/Shop.Api") == "https://dev.azure.com/acme/Shop/_git/Shop.Api"
    assert https_url("git@github.com:acme/shop-api.git") == "https://github.com/acme/shop-api.git"
    assert https_url("https://acme@dev.azure.com/acme/Shop/_git/Shop.Api") == "https://dev.azure.com/acme/Shop/_git/Shop.Api"
    s = Settings(_env_file=None, SYSTEM_ACCESSTOKEN="sys", GITHUB_TOKEN="gh")
    assert auth_header_for(s, "https://dev.azure.com/acme/Shop/_git/Shop.Api") == "Authorization: Bearer sys"
    assert auth_header_for(s, "git@github.com:acme/x.git").startswith("Authorization: Basic ")
    assert auth_header_for(Settings(_env_file=None), "https://dev.azure.com/a/b/_git/c") is None
