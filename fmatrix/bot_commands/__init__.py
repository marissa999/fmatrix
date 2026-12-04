from __future__ import annotations

from .base import CommandHandlerBase
from .router import CommandRouterMixin
from .listenbrainz import ListenBrainzCommandsMixin
from .discogs import DiscogsCommandsMixin


class CommandHandler(CommandRouterMixin, ListenBrainzCommandsMixin, DiscogsCommandsMixin, CommandHandlerBase):
    pass
