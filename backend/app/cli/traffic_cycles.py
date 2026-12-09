import argparse
import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from dishka import AsyncContainer, make_async_container

from app.core.config import AppConfig
from app.core.di.providers import get_core_providers
from app.core.restore_gate import restore_exclusively
from app.modules.providers import get_module_providers
from app.modules.subscriptions import (
    ListTerminalRenewalsUseCase,
    ListTrafficCycleReviewsUseCase,
    RecoverTerminalRenewalUseCase,
    RenewalRecoveryCommand,
    ResolveTrafficCycleResetUseCase,
    ReviewTrafficCycleDto,
)


def _timestamp(value: str) -> Optional[datetime]:
    if value == "none":
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("Timestamp must include a timezone")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Reconcile paid quota cycles")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("review-list")
    listing.add_argument("--limit", type=int, default=100)
    inspect = commands.add_parser("review-inspect")
    inspect.add_argument("attempt_id", type=UUID)
    resolve = commands.add_parser("review-resolve")
    resolve.add_argument("attempt_id", type=UUID)
    resolve.add_argument("--action", required=True, choices=["accept", "retry", "retire"])
    resolve.add_argument("--attempted-at", type=_timestamp, required=True)
    resolve.add_argument("--observed-reset-at", type=_timestamp, required=True)
    resolve.add_argument("--reason", required=True)
    resolve.add_argument("--no-inflight", action="store_true")
    resolve.add_argument("--verified-not-applied", action="store_true")
    resolve.add_argument("--maintenance-confirmed", action="store_true", required=True)
    renewals = commands.add_parser("renewal-list")
    renewals.add_argument("--limit", type=int, default=100)
    renewal_inspect = commands.add_parser("renewal-inspect")
    renewal_inspect.add_argument("order_id", type=int)
    renewal_resolve = commands.add_parser("renewal-resolve")
    renewal_resolve.add_argument("order_id", type=int)
    renewal_resolve.add_argument(
        "--action", choices=["verify", "restore_expiry", "disable_expired"], required=True
    )
    renewal_resolve.add_argument("--claim-at", type=_timestamp, required=True)
    renewal_resolve.add_argument("--pinned-expire-at", type=_timestamp, required=True)
    renewal_resolve.add_argument("--observed-expire-at", type=_timestamp, required=True)
    renewal_resolve.add_argument("--observed-status", required=True)
    renewal_resolve.add_argument("--observed-reset-at", type=_timestamp, required=True)
    renewal_resolve.add_argument("--observed-used-bytes", type=int, required=True)
    renewal_resolve.add_argument("--reason", required=True)
    renewal_resolve.add_argument("--no-inflight", action="store_true", required=True)
    renewal_resolve.add_argument("--maintenance-confirmed", action="store_true", required=True)
    return parser


@asynccontextmanager
async def _maintenance(config: AppConfig, *, required: bool) -> AsyncIterator[None]:
    if required:
        # This protects Remnashop processes sharing its media volume.
        # The operator must stop other legacy/reset writers separately.
        async with restore_exclusively(config.media_dir):
            yield
    else:
        yield


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, default=str, ensure_ascii=False) + "\n")
    sys.stdout.flush()


async def _run(args: argparse.Namespace) -> int:
    write = args.command in ("review-resolve", "renewal-resolve")
    if write and not args.maintenance_confirmed:
        raise ValueError("Stop the old writers and confirm the maintenance window")
    config = AppConfig.get()
    container = make_async_container(
        *get_core_providers(), *get_module_providers(), context={AppConfig: config}
    )
    try:
        async with _maintenance(config, required=write):
            if args.command.startswith("renewal-"):
                return await _renewal(args, container)
            async with container() as scope:
                if args.command == "review-list":
                    listing = await scope.get(ListTrafficCycleReviewsUseCase)
                    _print([asdict(item) for item in await listing.system(args.limit)])
                    return 0
                resolver = await scope.get(ResolveTrafficCycleResetUseCase)
                data = (
                    ReviewTrafficCycleDto(attempt_id=args.attempt_id)
                    if args.command == "review-inspect"
                    else ReviewTrafficCycleDto(
                        attempt_id=args.attempt_id,
                        action=args.action,
                        expected_attempted_at=args.attempted_at,
                        expected_reset_at=args.observed_reset_at,
                        reason=args.reason,
                        no_inflight=args.no_inflight,
                        verified_not_applied=args.verified_not_applied,
                    )
                )
                _print(asdict(await resolver.system(data)))
                return 0
    finally:
        await container.close()


async def _renewal(args: argparse.Namespace, container: AsyncContainer) -> int:
    async with container() as scope:
        if args.command == "renewal-list":
            listing = await scope.get(ListTerminalRenewalsUseCase)
            _print([asdict(item) for item in await listing.system(args.limit)])
            return 0
        recovery = await scope.get(RecoverTerminalRenewalUseCase)
        command = (
            RenewalRecoveryCommand(order_id=args.order_id)
            if args.command == "renewal-inspect"
            else RenewalRecoveryCommand(
                order_id=args.order_id,
                action=args.action,
                expected_claim_at=args.claim_at,
                expected_pinned_expire_at=args.pinned_expire_at,
                expected_panel_expire_at=args.observed_expire_at,
                expected_panel_status=args.observed_status,
                expected_reset_at=args.observed_reset_at,
                expected_used_bytes=args.observed_used_bytes,
                no_inflight=args.no_inflight,
                reason=args.reason,
            )
        )
        result = await recovery.system(command)
        _print(asdict(result))
        return 2 if result.outcome == "held" else 0


def main() -> None:
    args = _parser().parse_args()
    try:
        raise SystemExit(asyncio.run(_run(args)))
    except ValueError as error:
        # Invalid manifest details may contain secrets. Pydantic's full
        # exception renders the input; avoid echoing it to a terminal.
        _print(
            {
                "error": type(error).__name__,
                "detail": (
                    "Invalid manifest or argument" if hasattr(error, "errors") else str(error)
                ),
            }
        )
        raise SystemExit(1) from None
    except Exception as error:
        _print({"error": type(error).__name__})
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
