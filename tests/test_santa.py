from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import SantaMember
from app.services import santa, shopping
from app.services.errors import AccessDenied, ValidationError
from tests.conftest import FakeTelegramUser


async def _create_game(session, size):
    for user_id in range(1, size + 1):
        await shopping.upsert_user(session, FakeTelegramUser(id=user_id))
    game = await santa.create_game(session, host_id=1)
    for user_id in range(2, size + 1):
        await santa.join_game(session, user_id=user_id, token=game.invite_token)
    return game


@pytest.mark.parametrize("size", [3, 4, 5, 6, 12, 31, 100])
def test_draws_are_permutations_with_no_self_or_previous_recipient(size):
    members = [SantaMember(game_id=1, user_id=i) for i in range(size)]
    for _ in range(100):
        recipients = santa._draw_recipients(members)
        assert sorted(recipients) == list(range(size))
        for member, recipient in zip(members, recipients, strict=True):
            assert recipient not in (member.user_id, member.recipient_id)
            member.recipient_id = recipient


async def test_minimum_size_and_only_possible_draw_for_two(session):
    game = await _create_game(session, 1)
    with pytest.raises(ValidationError, match="два участника"):
        await santa.draw(session, user_id=1, game_id=game.id, expected_round=0)
    await shopping.upsert_user(session, FakeTelegramUser(id=2))
    await santa.join_game(session, user_id=2, token=game.invite_token)
    view = await santa.draw(session, user_id=1, game_id=game.id, expected_round=0)
    assert view.recipient(1).id == 2
    assert view.recipient(2).id == 1
    with pytest.raises(ValidationError, match="друг другу"):
        await santa.draw(session, user_id=1, game_id=game.id, expected_round=1)
    assert game.round_no == 1


async def test_invites_access_and_closed_registration(session):
    game = await _create_game(session, 4)
    other = await santa.create_game(session, host_id=1)
    assert other.invite_token != game.invite_token
    await shopping.upsert_user(session, FakeTelegramUser(id=5))
    with pytest.raises(ValidationError, match="недействительна"):
        await santa.join_game(session, user_id=5, token="bad")
    with pytest.raises(AccessDenied):
        await santa.get_game(session, user_id=2, game_id=other.id)
    with pytest.raises(AccessDenied):
        await santa.draw(session, user_id=2, game_id=game.id, expected_round=0)
    await santa.join_game(session, user_id=2, token=game.invite_token)
    view = await santa.draw(session, user_id=1, game_id=game.id, expected_round=0)
    assert set(view.members) == {1, 2, 3, 4}
    assert await santa.join_game(session, user_id=2, token=game.invite_token) == game
    with pytest.raises(ValidationError, match="закрыт"):
        await santa.join_game(session, user_id=5, token=game.invite_token)
    assert [g.id for g, _ in await santa.list_games(session, user_id=2)] == [game.id]
    assert other.round_no == 0


async def test_results_persist_and_stale_buttons_cannot_redraw(session):
    game = await _create_game(session, 7)
    view = await santa.draw(session, user_id=1, game_id=game.id, expected_round=0)
    first = {uid: view.recipient(uid).id for uid in view.players}
    view.members[1].notified = True
    await session.commit()
    async with async_sessionmaker(session.bind, expire_on_commit=False)() as reopened:
        with pytest.raises(ValidationError, match="уже прошла"):
            await santa.draw(reopened, user_id=1, game_id=game.id, expected_round=0)
        saved = await santa.get_game(reopened, user_id=2, game_id=game.id)
        assert {uid: saved.recipient(uid).id for uid in saved.players} == first
        assert len(saved.pending) == 6
        with pytest.raises(AccessDenied):
            await santa.draw(reopened, user_id=2, game_id=game.id, expected_round=1)
        new = await santa.draw(reopened, user_id=1, game_id=game.id, expected_round=1)
        assert new.game.round_no == 2
        assert len(new.pending) == 7
        assert set(first) == {new.recipient(uid).id for uid in new.players}
        assert all(new.recipient(uid).id not in (uid, first[uid]) for uid in new.players)
