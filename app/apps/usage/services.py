from datetime import datetime, timedelta
from decimal import Decimal

from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.config.models import Configuration
from apps.enrollment.balance_row import BalanceRow
from apps.enrollment.billing_scope import resolve_billing_scope
from apps.enrollment.billing_snapshot import build_billing_snapshot
from apps.enrollment.models import Enrollment
from apps.enrollment.schemas import AcquisitionType, Bundle, FreemiumQuota
from apps.enrollment.services import borrow_enrollment, get_active_enrollments

from . import usage_lock
from .models import Usage
from .schemas import UsageConsumption

TRANSCRIBE_TRIAL_QUOTA = Decimal("20")
TRANSCRIBE_TRIAL_MINUTES = 20


async def get_or_create_transcribe_trial(
    tenant_id: str,
    user_id: str,
) -> Enrollment:
    trial = await Enrollment.find_one({
        "tenant_id": tenant_id,
        "user_id": user_id,
        "acquisition_type": AcquisitionType.trial,
    })
    if trial:
        return trial

    trial = Enrollment(
        user_id=user_id,
        tenant_id=tenant_id,
        acquisition_type=AcquisitionType.trial,
        status="active",
        expire_at=None,
        bundles=[Bundle(asset="coin", quota=TRANSCRIBE_TRIAL_QUOTA)],
        meta_data={
            "service": "transcribe",
            "trial_minutes": TRANSCRIBE_TRIAL_MINUTES,
        },
    )
    await trial.save()
    return trial


async def get_or_create_freemium_enrollment(
    tenant_id: str, user_id: str, freemium_quotas: FreemiumQuota
) -> Enrollment:
    now = datetime.now()
    # Check if the user has an active freemium enrolment
    freemium_enrollment = await Enrollment.find_one({
        "tenant_id": tenant_id,
        "user_id": user_id,
        "acquisition_type": "freemium",
        "status": "active",
        "starte_at": {"$lte": now},
        "expire_at": {"$gt": now},  # Still active for the current period
    })

    if freemium_enrollment:
        return freemium_enrollment

    freemium_enrollment = Enrollment(
        user_id=user_id,
        tenant_id=tenant_id,
        acquisition_type=AcquisitionType.freemium,
        status="active",
        start_at=now,
        expire_at=now + timedelta(days=freemium_quotas.period_days),
        bundles=freemium_quotas.bundles,
        variant=freemium_quotas.variant,
    )
    await freemium_enrollment.save()
    return freemium_enrollment


async def get_freemium_quota(tenant_id: str) -> object:  # ruff: ignore[unused-async]
    return None
    FreemiumQuota(bundles=[Bundle(asset="token", quota=20)], days=1, variant=None)


async def use_freemium_quota(
    tenant_id: str,
    user_id: str,
    asset: str,
    amount: Decimal,
    variant: str | None = None,
) -> None:
    freemium_quota = await get_freemium_quota(tenant_id)
    if freemium_quota is None:
        return

    # Step 1: Get or create freemium enrolment
    freemium_enrollment: Enrollment = await get_or_create_freemium_enrollment(
        tenant_id=tenant_id,
        user_id=user_id,
        asset=asset,
        freemium_quota=freemium_quota,
        variant=variant,
    )

    # Consume from freemium quota first
    if freemium_enrollment:
        return await use_enrollment_quota(
            enrollment=freemium_enrollment, asset=asset, amount=amount
        )

    return


async def use_enrollment_quota(
    enrollment: Enrollment | BalanceRow,
    asset: str,
    amount: Decimal,
    leftover_bundles: list[Bundle] | None = None,
) -> tuple[Enrollment | BalanceRow, Decimal, list[Bundle]]:
    """
    Use a specified quota from the enrollment's leftover bundles for a given asset.

    :param enrollment: The enrollment object containing the bundles.
    :param asset: The asset for which quota is being consumed.
    :param amount: The amount of quota to consume.
    :return: A tuple with the updated enrollment, the amount used,
    and the updated leftover bundles.
    """
    # Retrieve the leftover bundles associated with the enrollment
    if leftover_bundles is None:
        # A spend starts from the database, never the cache.
        leftover_bundles = await enrollment.get_leftover_bundles(fresh=True)

    # Find the first bundle matching the specified asset
    matching_bundle_index = None
    for i, bundle in enumerate(leftover_bundles):
        if bundle.asset == asset:
            matching_bundle_index = i
            break
    else:
        # No matching bundle found, return without modifying anything
        return

    matching_bundle = leftover_bundles[matching_bundle_index]

    # If the bundle's quota is larger than the amount to use,
    # deduct the amount and return
    if matching_bundle.quota >= amount:
        matching_bundle.quota -= amount
        return enrollment, amount, leftover_bundles

    # If the bundle's quota is less than or equal to the amount,
    # use the full bundle and remove it
    leftover_bundles.pop(matching_bundle_index)
    return enrollment, matching_bundle.quota, leftover_bundles


async def select_enrollment(
    tenant_id: str,
    user_id: str,
    asset: str,
    amount: Decimal = Decimal(1),
    variant: str | None = None,
    enrollment_id: str | None = None,
    workspace_id: str | None = None,
    allow_trial: bool = False,
    exclude_ids: set[str] | None = None,
) -> tuple[list[tuple[BalanceRow, Decimal, list[Bundle]]], Decimal]:
    residual = amount
    selected_enrollments = []

    # freemium = await use_freemium_quota(
    #     tenant_id=tenant_id,
    #     user_id=user_id,
    #     asset=asset,
    #     amount=amount,
    #     variant=variant,
    # )
    # if freemium:
    #     freemium_enrollment, freemium_quota, leftover_bundles = freemium
    #     selected_enrollments.append(
    #         (freemium_enrollment, freemium_quota, leftover_bundles)
    #     )
    #     residual -= freemium_quota

    active_enrollments = await get_active_enrollments(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=workspace_id,
        asset=asset,
        variant=variant,
        enrollment_id=enrollment_id,
    )
    if exclude_ids:
        active_enrollments = [
            e for e in active_enrollments if e.uid not in exclude_ids
        ]

    if allow_trial:
        active_enrollments.sort(
            key=lambda enrollment: enrollment.acquisition_type
            != AcquisitionType.trial
        )
    else:
        active_enrollments = [
            enrollment
            for enrollment in active_enrollments
            if enrollment.acquisition_type != AcquisitionType.trial
        ]

    # A spend writes a new leftover under the lock: it starts from the database.
    leftovers = await Enrollment.get_leftover_bundles_map(
        active_enrollments, fresh=True
    )
    for enrollment in active_enrollments:
        using = await use_enrollment_quota(
            enrollment=enrollment,
            asset=asset,
            amount=residual,
            leftover_bundles=leftovers[enrollment.uid],
        )
        if not using:
            continue

        enrollment, using_quota, leftover_bundles = using
        residual -= using_quota
        selected_enrollments.append((enrollment, using_quota, leftover_bundles))
        if residual == 0:
            break

    return selected_enrollments, residual


async def drawable_units(
    tenant_id: str,
    user_id: str,
    asset: str,
    *,
    workspace_id: str | None = None,
    variant: str | None = None,
) -> Decimal:
    """
    Return what a usage could draw now without borrowing.

    The same pools in the same order as ``create_usage``: the workspace's
    enrollments, then the user's personal ones, each enrollment counted once.
    Trial enrollments are left out, as ``create_usage`` leaves them out for
    every usage that is not a coin transcription.
    """
    pool = await drawable_pool(
        tenant_id, user_id, asset, workspace_id=workspace_id, variant=variant
    )
    return sum((quota for _, quota in pool), Decimal(0))


async def drawable_pool(
    tenant_id: str,
    user_id: str,
    asset: str,
    *,
    workspace_id: str | None = None,
    variant: str | None = None,
) -> list[tuple[BalanceRow, Decimal]]:
    """Return the enrollments ``drawable_units`` counts, with what each has left."""
    everything = Decimal("Infinity")
    pool, _ = await select_enrollment(
        tenant_id=tenant_id,
        user_id=user_id,
        asset=asset,
        amount=everything,
        variant=variant or None,
        workspace_id=workspace_id,
    )
    found = [(enrollment, quota) for enrollment, quota, _ in pool]
    if workspace_id:
        personal, _ = await select_enrollment(
            tenant_id=tenant_id,
            user_id=user_id,
            asset=asset,
            amount=everything,
            variant=variant or None,
            workspace_id=None,
            exclude_ids={enrollment.uid for enrollment, *_ in pool},
        )
        found += [(enrollment, quota) for enrollment, quota, _ in personal]
    return found


async def _is_lent(tenant_id: str, asset: str, *, wanted: bool) -> bool:
    """Tell whether the tenant lends this asset (configuration; coins by default)."""
    return wanted and asset in await Configuration.borrowable(tenant_id)


async def create_usage(
    tenant_id: str,
    user_id: str,
    asset: str,
    amount: Decimal = Decimal(1),
    variant: str | None = None,
    enrollment_id: str | None = None,
    meta_data: dict | None = None,
    borrow: bool = False,
    workspace_id: str | None = None,
    idempotency_key: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
) -> Usage:
    if amount <= 0:
        raise BaseHTTPException(
            status_code=422,
            error_code="invalid_usage_amount",
            message="Usage amount must be greater than zero",
        )
    # Toolkit historically sent variant=""; treat blank as unrestricted pool.
    variant = variant or None

    if idempotency_key:
        existing = await Usage.find_one({
            "tenant_id": tenant_id,
            "idempotency_key": idempotency_key,
            "is_deleted": False,
        })
        if existing:
            return existing

    postpaid = await Configuration.is_postpaid(tenant_id)
    snapshot = None
    if postpaid:
        scoped_user_id, scoped_workspace_id = resolve_billing_scope(
            authenticated_user_id=user_id,
            user_id=user_id,
            workspace_id=workspace_id,
        )
        snapshot = await build_billing_snapshot(
            tenant_id=tenant_id,
            asset=asset,
            user_id=scoped_user_id,
            workspace_id=scoped_workspace_id,
            variant=variant,
        )
        if snapshot.overdue:
            raise BaseHTTPException(
                status_code=402,
                error_code="overdue_debt",
                message="Outstanding borrowed debt is overdue; settle before new usage",
            )

    allow_trial = (
        asset == "coin" and (meta_data or {}).get("service") == "transcribe"
    )
    if allow_trial:
        await get_or_create_transcribe_trial(tenant_id, user_id)

    enrollment_quotas, residual = await select_enrollment(
        tenant_id=tenant_id,
        user_id=user_id,
        asset=asset,
        amount=amount,
        variant=variant,
        enrollment_id=enrollment_id,
        workspace_id=workspace_id,
        allow_trial=allow_trial,
    )

    # Personal gifted/purchased packs (no workspace_id) remain usable when
    # the task runs under a team workspace but the pool is empty.
    # Pass 1 already drained every enrollment it saw. The personal query can
    # return those same enrollments again (workspace_id == user_id, or a team
    # pack bought by this user), with leftovers read before this usage, so
    # they are excluded: one enrollment is drawn at most once per usage.
    if workspace_id and residual > 0:
        personal_quotas, personal_residual = await select_enrollment(
            tenant_id=tenant_id,
            user_id=user_id,
            asset=asset,
            amount=residual,
            variant=variant,
            enrollment_id=None,
            workspace_id=None,
            allow_trial=allow_trial,
            exclude_ids={enrollment.uid for enrollment, *_ in enrollment_quotas},
        )
        enrollment_quotas.extend(personal_quotas)
        residual = personal_residual

    lent = await _is_lent(tenant_id, asset, wanted=bool(borrow and postpaid))
    if residual > 0 and not lent:
        raise BaseHTTPException(
            status_code=402,
            error_code="insufficient_enrollment",
            message=(
                "Not enough available resources in active enrollments for the usage"
            ),
        )
    elif borrow and residual > 0:
        assert snapshot is not None  # postpaid path always built snapshot above
        if residual > snapshot.remaining_headroom:
            raise BaseHTTPException(
                status_code=402,
                error_code="insufficient_credit",
                message=(
                    f"Credit headroom {snapshot.remaining_headroom} is less than "
                    f"required borrow {residual}"
                ),
            )
        borrowed_enrollment = await borrow_enrollment(
            tenant_id, user_id, asset, residual, variant, workspace_id=workspace_id
        )
        enrollment_quotas.append((borrowed_enrollment, residual, []))

    consumptions: list[UsageConsumption] = []
    consumed_total = Decimal(0)
    for enrollment, quota, leftover_bundles in enrollment_quotas:
        if quota <= 0:
            continue
        consumption = UsageConsumption(
            enrollment_id=enrollment.uid,
            amount=quota,
            leftover_bundles=leftover_bundles,
        )
        consumptions.append(consumption)
        consumed_total += quota

    if consumed_total != amount:
        raise BaseHTTPException(
            status_code=500,
            error_code="usage_allocation_mismatch",
            message=(
                f"Internal allocation mismatch: allocated {consumed_total} "
                f"for requested {amount}"
            ),
        )

    item = Usage(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=workspace_id,
        asset=asset,
        amount=amount,
        variant=variant,
        meta_data=meta_data,
        idempotency_key=idempotency_key,
        actor_type=actor_type,
        actor_id=actor_id,
        consumptions=consumptions,
    )
    return item


async def record_usage(
    *,
    tenant_id: str,
    user_id: str,
    asset: str,
    workspace_id: str | None = None,
    **kwargs: object,
) -> Usage:
    """
    Compute and save a usage while holding the leases for every coin it may
    touch, so concurrent usages for the same coins run one after another and
    each is fully deducted (see usage_lock).
    """
    keys = await usage_lock.keys_for(
        tenant_id, user_id, workspace_id, asset, drawable=True
    )
    for _ in range(5):  # enrollments appearing on every try is not normal
        async with usage_lock.hold(keys):
            # An enrollment created after the keys were read would not be
            # covered; read again under the leases and widen if needed.
            current = await usage_lock.keys_for(
                tenant_id, user_id, workspace_id, asset, drawable=True
            )
            if current <= keys:
                item = await create_usage(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    asset=asset,
                    workspace_id=workspace_id,
                    **kwargs,
                )
                if item.id is None:  # an idempotent replay is already saved
                    await item.save()
                return item
        keys |= current
    raise BaseHTTPException(
        status_code=503,
        error_code="usage_busy",
        message="The coins for this usage keep changing; retry",
    )
