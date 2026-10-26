"""Recoverable local-ban workflow across the review and legacy repositories."""

from collections.abc import Awaitable, Callable

from src.editorial.services.teacher_review_service import TeacherReviewService


class TeacherReviewModeratorActions:
    def __init__(
        self,
        service: TeacherReviewService,
        *,
        bot_id: int,
        ban_writer: Callable[[int, int, int], Awaitable[bool]] | None = None
    ):
        self.service, self.bot_id = service, bot_id
        self.ban_writer = ban_writer

    async def _perform(self, channel_id, operation):
        if operation is None or operation.completed:
            return
        writer = self.ban_writer
        if writer is None:
            from src.core_database.database import CrudBannedUser

            writer = CrudBannedUser.add_local_ban
        await writer(operation.author_id, operation.tg_channel_id, self.bot_id)
        await self.service.complete_local_ban(channel_id=channel_id, request_id=operation.request_id)

    async def ban(self, *, channel_id: int, request_id: int, moderator_id: int) -> None:
        operation = await self.service.request_local_ban(
            channel_id=channel_id, request_id=request_id, moderator_id=moderator_id
        )
        await self._perform(channel_id, operation)

    async def recover_bans(self, *, channel_id: int) -> None:
        for operation in await self.service.pending_local_bans(channel_id=channel_id):
            await self._perform(channel_id, operation)
