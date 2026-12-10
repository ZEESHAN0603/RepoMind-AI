import uuid
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.chat_message import ChatMessage
from app.models.repository import Repository


async def _register_and_login(client: AsyncClient, email: str) -> tuple[str, dict[str, str]]:
    await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Chat Tester", "email": email, "password": "Password123!"},
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    me_res = await client.get("/api/v1/auth/me", headers=headers)
    return me_res.json()["id"], headers


@pytest.mark.asyncio
async def test_conversation_create_delete_and_ownership_isolation(
    client: AsyncClient,
    db_session: AsyncSession,
):
    owner_id, owner_headers = await _register_and_login(client, "b12-owner@repomind.ai")
    _, other_headers = await _register_and_login(client, "b12-other@repomind.ai")

    repo_id = str(uuid.uuid4())
    db_session.add(
        Repository(
            id=repo_id,
            owner_id=owner_id,
            name="chat-repo",
            owner="tester",
            repository_url="https://github.com/tester/chat-repo",
        )
    )
    await db_session.commit()

    # 1. Create two conversations
    c1_res = await client.post(
        f"/api/v1/repositories/{repo_id}/conversations",
        json={},
        headers=owner_headers,
    )
    assert c1_res.status_code == 201
    c1_id = c1_res.json()["id"]

    c2_res = await client.post(
        f"/api/v1/repositories/{repo_id}/conversations",
        json={"title": "Second inquiry"},
        headers=owner_headers,
    )
    assert c2_res.status_code == 201
    c2_id = c2_res.json()["id"]

    # Send a message in c1 (unindexed diagnostic path works without external LLM)
    msg_res = await client.post(
        f"/api/v1/repositories/{repo_id}/conversations/{c1_id}/messages",
        json={"prompt": "Where is auth handled?"},
        headers=owner_headers,
    )
    assert msg_res.status_code == 200

    # 2. Cross-user access is rejected for read & delete
    assert (
        await client.get(
            f"/api/v1/repositories/{repo_id}/conversations/{c1_id}",
            headers=other_headers,
        )
    ).status_code in (403, 404)
    assert (
        await client.delete(
            f"/api/v1/repositories/{repo_id}/conversations/{c1_id}",
            headers=other_headers,
        )
    ).status_code in (403, 404)

    # 3. Delete c1 and verify cascade + c2 untouched
    del_res = await client.delete(
        f"/api/v1/repositories/{repo_id}/conversations/{c1_id}",
        headers=owner_headers,
    )
    assert del_res.status_code == 204

    # Deleted conversation returns 404
    assert (
        await client.get(
            f"/api/v1/repositories/{repo_id}/conversations/{c1_id}",
            headers=owner_headers,
        )
    ).status_code == 404

    # No orphaned messages remain
    orphan_msgs = (
        await db_session.execute(
            select(ChatMessage).where(ChatMessage.conversation_id == c1_id)
        )
    ).scalars().all()
    assert len(orphan_msgs) == 0

    # c2 remains intact
    list_res = await client.get(
        f"/api/v1/repositories/{repo_id}/conversations",
        headers=owner_headers,
    )
    assert list_res.status_code == 200
    remaining_ids = [c["id"] for c in list_res.json()]
    assert remaining_ids == [c2_id]
