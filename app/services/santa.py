from __future__ import annotations

from dataclasses import dataclass
from secrets import SystemRandom

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SantaGame, SantaMember, User
from app.services.errors import AccessDenied, ValidationError
from app.services.tokens import generate_public_token


@dataclass
class GameView:
    game: SantaGame
    players: dict[int, User]
    members: dict[int, SantaMember]

    @property
    def pending(self) -> list[SantaMember]:
        return [m for m in self.members.values() if m.recipient_id is not None and not m.notified]

    def recipient(self, user_id: int) -> User:
        recipient_id = self.members[user_id].recipient_id
        if recipient_id is None:
            raise ValidationError("Подарки ещё не распределены.")
        return self.players[recipient_id]


async def create_game(session: AsyncSession, *, host_id: int) -> SantaGame:
    game = SantaGame(host_id=host_id, invite_token=generate_public_token())
    session.add(game)
    await session.flush()
    session.add(SantaMember(game_id=game.id, user_id=host_id))
    await session.flush()
    return game


async def join_game(session: AsyncSession, *, user_id: int, token: str) -> SantaGame:
    # Joining and drawing both lock the game so a late join cannot miss the draw.
    game = await session.scalar(
        select(SantaGame).where(SantaGame.invite_token == token)
        .with_for_update().execution_options(populate_existing=True)
    )
    if game is None:
        raise ValidationError("Ссылка на игру недействительна.")
    if await session.get(SantaMember, (game.id, user_id)) is None:
        if game.round_no:
            raise ValidationError("Подарки уже распределены. Набор участников закрыт.")
        session.add(SantaMember(game_id=game.id, user_id=user_id))
        await session.flush()
    return game


async def list_games(session: AsyncSession, *, user_id: int) -> list[tuple[SantaGame, User]]:
    rows = await session.execute(
        select(SantaGame, User)
        .join(SantaMember, SantaMember.game_id == SantaGame.id)
        .join(User, User.id == SantaGame.host_id)
        .where(SantaMember.user_id == user_id)
        .order_by(SantaGame.id.desc())
    )
    return list(rows.tuples())


async def get_game(
    session: AsyncSession, *, user_id: int, game_id: int, host_only: bool = False, lock: bool = False
) -> GameView:
    game = await session.get(SantaGame, game_id, with_for_update=lock, populate_existing=True)
    if game is None or await session.get(SantaMember, (game_id, user_id)) is None:
        raise AccessDenied("Игра не найдена или вы в ней не участвуете.")
    if host_only and game.host_id != user_id:
        raise AccessDenied("Распределять подарки может только создатель игры.")
    rows = await session.execute(
        select(SantaMember, User)
        .join(User, User.id == SantaMember.user_id)
        .where(SantaMember.game_id == game_id)
        .order_by(User.id != game.host_id, User.id)
        .execution_options(populate_existing=True)
    )
    players, members = {}, {}
    for member, user in rows:
        players[user.id] = user
        members[user.id] = member
    return GameView(game, players, members)


def _draw_recipients(members: list[SantaMember]) -> list[int]:
    if len(members) < 2:
        raise ValidationError("Нужно хотя бы два участника. Пригласите друзей по ссылке.")
    if len(members) == 2 and members[0].recipient_id is not None:
        raise ValidationError("Вдвоём можно дарить только друг другу. Другого распределения нет.")

    # Rejection sampling keeps all valid permutations equally likely. With 3+
    # players we can also exclude everyone's previous recipient on a redraw.
    recipients = [member.user_id for member in members]
    rng = SystemRandom()
    while True:
        rng.shuffle(recipients)
        if all(r != m.user_id and r != m.recipient_id for m, r in zip(members, recipients)):
            return recipients


async def draw(
    session: AsyncSession, *, user_id: int, game_id: int, expected_round: int
) -> GameView:
    view = await get_game(session, user_id=user_id, game_id=game_id, host_only=True, lock=True)
    if view.game.round_no != expected_round:
        raise ValidationError("Эта жеребьёвка уже прошла. Обновите игру.")
    members = list(view.members.values())
    recipients = _draw_recipients(members)
    if expected_round:
        # Release the old unique (game, recipient) slots within this transaction.
        for member in members:
            member.recipient_id = None
        await session.flush()
    for member, recipient in zip(members, recipients):
        member.recipient_id = recipient
        member.notified = False
    view.game.round_no += 1
    await session.flush()
    return view
