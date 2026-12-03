"""共享剪切板：公开可读，撤销权由权限码决定而不是角色名。

读接口只回一个 ``can_revoke``：能不能撤。它和 DELETE 用同一个谓词算出，
所以管理员在别人的链接上也能拿到按钮，而且点下去真的能成——不会出现
「按钮在、点了 403」。最后两条用例就是钉这一点的。
"""

from __future__ import annotations

import re

# uuid4 的 32 位十六进制，和路由里的校验同一套形状
CLIP_CODE = re.compile(r"^[0-9a-f]{32}$")


def _create(api, token: str, body: str = "一段日志", title: str = "") -> str:
    response = api.post("/api/clips", {"title": title, "body": body}, token=token)
    assert response.status == 201
    code = response.data["code"]
    assert CLIP_CODE.match(code)
    return code


def test_create_reports_revokable_and_withholds_the_owner(api):
    token = api.token(api.seed_user("clip@example.com"))

    response = api.post("/api/clips", {"body": "日志正文"}, token=token)

    assert response.status == 201
    # 刚创建的一定能撤，不必再发一次读请求去问
    assert response.data["can_revoke"] is True
    assert response.data["body"] == "日志正文"
    # owner_id 不出境：否则任何拿到 code 的人都知道这条属于谁
    assert "owner_id" not in response.data


def test_anonymous_read_is_public_but_grants_nothing(api):
    token = api.token(api.seed_user("clip@example.com"))
    code = _create(api, token)

    response = api.get(f"/api/clips/{code}")

    assert response.status == 200
    assert response.data["body"] == "一段日志"
    assert response.data["can_revoke"] is False


def test_owner_read_from_another_device_can_revoke(api):
    # 换设备就是换 token 来源：只要还是本人，就该看到撤销按钮
    token = api.token(api.seed_user("clip@example.com"))
    code = _create(api, token)

    response = api.get(f"/api/clips/{code}", token=token)

    assert response.status == 200
    assert response.data["can_revoke"] is True


def test_another_member_reads_but_cannot_revoke(api):
    owner_token = api.token(api.seed_user("owner@example.com"))
    reader_token = api.token(api.seed_user("reader@example.com"))
    code = _create(api, owner_token)

    response = api.get(f"/api/clips/{code}", token=reader_token)

    assert response.status == 200
    assert response.data["can_revoke"] is False


def test_admin_sees_the_button_on_someone_elses_clip(api):
    owner_token = api.token(api.seed_user("owner@example.com"))
    admin_token = api.token(api.seed_user("admin@example.com", role="admin"))
    code = _create(api, owner_token)

    response = api.get(f"/api/clips/{code}", token=admin_token)

    assert response.status == 200
    # 不是他发的，但持 clip:delete:any
    assert response.data["can_revoke"] is True


def test_admin_revoke_matches_the_reported_button(api):
    owner_token = api.token(api.seed_user("owner@example.com"))
    admin_token = api.token(api.seed_user("admin@example.com", role="admin"))
    code = _create(api, owner_token)

    # 先确认页面会给按钮，再确认按钮点下去不会 403：两条判断必须同源
    assert api.get(f"/api/clips/{code}", token=admin_token).data["can_revoke"] is True
    assert api.delete(f"/api/clips/{code}", token=admin_token).status == 200
    assert api.get(f"/api/clips/{code}").status == 404


def test_the_read_response_has_no_authorship_field(api):
    owner_token = api.token(api.seed_user("owner@example.com"))
    admin_token = api.token(api.seed_user("admin@example.com", role="admin"))
    code = _create(api, owner_token)

    # 只有 can_revoke，没有 mine：撤销动作对本人和管理员完全一样
    for token in (owner_token, admin_token, None):
        payload = api.get(f"/api/clips/{code}", token=token).data
        assert "mine" not in payload


def test_a_token_that_cannot_be_decoded_still_reads(api):
    token = api.token(api.seed_user("clip@example.com"))
    code = _create(api, token)

    response = api.get(f"/api/clips/{code}", token="not-a-jwt")

    # 内容本来就该能读，认不出人只是没有身份，不该 401
    assert response.status == 200
    assert response.data["can_revoke"] is False


def test_a_revoked_token_degrades_to_anonymous(api):
    user_id = api.seed_user("clip@example.com")
    token = api.token(user_id)
    code = _create(api, token)
    # 改密码 / 登出会把 token_invalidated_at 打到当前时刻之后，旧 token 立刻作废
    api.execute(
        "UPDATE users SET token_invalidated_at = datetime('now', '+60 seconds') "
        "WHERE id = ?",
        (user_id,),
    )

    response = api.get(f"/api/clips/{code}", token=token)

    assert response.status == 200
    assert response.data["can_revoke"] is False


def test_revoke_makes_the_link_dead_for_everyone(api):
    token = api.token(api.seed_user("clip@example.com"))
    code = _create(api, token)

    revoked = api.delete(f"/api/clips/{code}", token=token)

    assert revoked.status == 200
    assert revoked.data["code"] == code
    assert api.get(f"/api/clips/{code}").status == 404


def test_a_stranger_cannot_revoke(api):
    owner_token = api.token(api.seed_user("owner@example.com"))
    stranger_token = api.token(api.seed_user("reader@example.com"))
    code = _create(api, owner_token)

    response = api.delete(f"/api/clips/{code}", token=stranger_token)

    assert response.status == 403
    # 拒绝之后链接仍然有效
    assert api.get(f"/api/clips/{code}").status == 200