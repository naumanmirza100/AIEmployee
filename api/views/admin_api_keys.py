"""Super-admin API for company API keys, pricing, quotas, and key requests.

All endpoints require IsAuthenticated + IsAdmin (staff/superuser). This is the
control panel backend for the Super Admin Dashboard.
"""
import logging
from datetime import timedelta as _td

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from api.permissions import IsAdmin
from core.models import (
    AGENT_CHOICES,
    AGENT_DEFAULT_PROVIDER,
    PROVIDER_CHOICES,
    AdminPricingConfig,
    AgentProviderUsage,
    AgentTokenQuota,
    Company,
    CompanyAPIKey,
    CompanyModulePurchase,
    KeyRequest,
    PlatformAPIKey,
    WeeklyResetLog,
    KeyEventLog,
    AgentPlan,
)

logger = logging.getLogger(__name__)

# Resolved live from the Agent table — see core.api_key_service._ValidAgents.
from core.api_key_service import (  # noqa: E402
    VALID_AGENTS, provider_supported, unsupported_provider_message,
)

VALID_PROVIDERS = {name for name, _ in PROVIDER_CHOICES}


# ----------------------------------------------------------------------------
# Keys — assign / revoke managed keys + view BYOK (masked)
# ----------------------------------------------------------------------------

def _serialize_admin_key(key: CompanyAPIKey):
    return {
        'id': key.id,
        'company_id': key.company_id,
        'company_name': key.company.name,
        'agent_name': key.agent_name,
        'agent_label': key.get_agent_name_display(),
        'provider': key.provider,
        'mode': key.mode,
        'masked': key.masked_display,
        'status': key.status,
        'assigned_by': key.assigned_by.username if key.assigned_by else None,
        'renewal_period': key.renewal_period,
        'valid_until': key.valid_until.isoformat() if key.valid_until else None,
        'tokens_per_period': key.tokens_per_period,
        'reset_interval_days': getattr(key, 'reset_interval_days', 7),
        'created_at': key.created_at.isoformat(),
        'updated_at': key.updated_at.isoformat(),
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def list_all_keys(request):
    """List every CompanyAPIKey across all companies (paginated).

    Query params:
      - company_id, agent_name, mode, status, provider, search (company name)

    Only shows keys where the company has an active purchase for that agent.
    Deactivated agents (cancelled/admin_deactivated) are excluded automatically.
    """
    # Only show keys where the company has an active purchase for that agent.
    # Uses EXISTS subquery — efficient regardless of purchase count.
    from django.db.models import OuterRef, Exists
    active_purchase_sq = CompanyModulePurchase.objects.filter(
        company_id=OuterRef('company_id'),
        module_name=OuterRef('agent_name'),
        status='active',
    )
    qs = (
        CompanyAPIKey.objects
        .select_related('company', 'assigned_by')
        .annotate(has_active_purchase=Exists(active_purchase_sq))
        .filter(has_active_purchase=True)
        .order_by('-updated_at')
    )

    company_id = request.GET.get('company_id')
    if company_id:
        qs = qs.filter(company_id=company_id)
    for field in ('agent_name', 'mode', 'status', 'provider'):
        val = request.GET.get(field)
        if val:
            qs = qs.filter(**{field: val})
    search = request.GET.get('search')
    if search:
        qs = qs.filter(company__name__icontains=search)

    page = int(request.GET.get('page', 1))
    limit = min(int(request.GET.get('limit', 20)), 100)
    total = qs.count()
    start = (page - 1) * limit
    items = list(qs[start:start + limit])

    # Fetch quotas for this page's (company_id, agent_name) pairs in one query
    pairs = {(k.company_id, k.agent_name) for k in items}
    quota_map = {}
    if pairs:
        company_ids = {p[0] for p in pairs}
        agent_names = {p[1] for p in pairs}
        for q in AgentTokenQuota.objects.filter(company_id__in=company_ids, agent_name__in=agent_names):
            quota_map[(q.company_id, q.agent_name)] = q

    def _serialize_with_quota(key):
        data = _serialize_admin_key(key)
        q = quota_map.get((key.company_id, key.agent_name))
        if q:
            data['quota'] = {
                'id': q.id,
                'included_tokens': q.included_tokens,
                'used_tokens': q.used_tokens,
                'managed_included_tokens': q.managed_included_tokens,
                'managed_used_tokens': q.managed_used_tokens,
            }
        else:
            data['quota'] = None
        return data

    return Response({
        'status': 'success',
        'total': total,
        'page': page,
        'limit': limit,
        'keys': [_serialize_with_quota(k) for k in items],
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def assign_managed_key(request):
    """Assign (or replace) a managed key for a (company, agent).

    Body: {
      company_id, agent_name, provider, api_key, request_id?,
      managed_tokens?,       # tokens per weekly reset cycle
      renewal_period?,       # 'none' | 'monthly' | 'yearly'  (default 'none')
      duration_months?,      # integer — how many months valid (used to compute valid_until)
      reset_tokens?          # bool, default True
    }
    If `request_id` is passed, the matching KeyRequest is marked approved.
    Tokens always reset weekly when renewal_period != 'none'.
    """
    try:
        return _assign_managed_key_impl(request)
    except Exception as exc:
        logger.error(
            "assign_managed_key failed (user=%s, payload=%s): %s",
            getattr(request.user, 'id', None), request.data, exc,
            exc_info=True,
        )
        return Response(
            {
                'status': 'error',
                'message': 'Could not assign the managed key. Please try again.',
                'detail': str(exc),
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


def _assign_managed_key_impl(request):
    company_id = request.data.get('company_id')
    agent_name = (request.data.get('agent_name') or '').strip()
    provider = (request.data.get('provider') or 'openai').strip()
    api_key = (request.data.get('api_key') or '').strip()
    request_id = request.data.get('request_id')
    reset_tokens = bool(request.data.get('reset_tokens', True))
    renewal_period = (request.data.get('renewal_period') or 'none').strip()
    if renewal_period not in ('none', 'monthly', 'yearly'):
        renewal_period = 'none'

    # How often the token quota resets (days). Admin-chosen; default 7 = weekly.
    # Clamped to a sane 1..365 range.
    try:
        reset_interval_days = int(request.data.get('reset_interval_days') or 7)
    except (TypeError, ValueError):
        reset_interval_days = 7
    reset_interval_days = max(1, min(reset_interval_days, 365))

    # duration_months: how long the key is valid (admin input)
    try:
        duration_months = int(request.data.get('duration_months') or 0)
    except (TypeError, ValueError):
        duration_months = 0

    if not company_id or agent_name not in VALID_AGENTS or provider not in VALID_PROVIDERS:
        return Response({'status': 'error', 'message': 'Missing or invalid fields'},
                        status=status.HTTP_400_BAD_REQUEST)
    if not provider_supported(agent_name, provider):
        return Response({'status': 'error', 'code': 'unsupported_provider',
                         'message': unsupported_provider_message(agent_name, provider)},
                        status=status.HTTP_400_BAD_REQUEST)
    if len(api_key) < 10:
        return Response({'status': 'error', 'message': 'API key looks too short'},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        api_key.encode('latin-1')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return Response({'status': 'error', 'message': 'API key contains invalid characters. Paste only the plain key text.'},
                        status=status.HTTP_400_BAD_REQUEST)

    # Validate the pasted key against the provider BEFORE saving. Without this
    # a typo'd or wrong-provider key would be saved silently, and the company
    # user would only see the failure later — at first LLM call — as
    # "managed key was rejected by the provider". Reuses the same provider
    # probe used for BYOK validation. On timeout/network errors the helper
    # returns valid=True so a transient outage does not block legitimate keys.
    from api.views.company_api_keys import _validate_byok_key
    is_valid, validation_error = _validate_byok_key(provider, api_key)
    if not is_valid:
        return Response(
            {
                'status': 'error',
                'message': (
                    f'{validation_error} '
                    f'Make sure the key matches the selected provider ({provider}).'
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        company = Company.objects.get(pk=company_id)
    except Company.DoesNotExist:
        return Response({'status': 'error', 'message': 'Company not found'},
                        status=status.HTTP_404_NOT_FOUND)

    pricing_conf = AdminPricingConfig.objects.filter(agent_name=agent_name).first()
    # tokens_per_period: per weekly reset; fall back to pricing config default
    managed_tokens_override = request.data.get('managed_tokens')
    if managed_tokens_override is not None and str(managed_tokens_override).strip() != '':
        try:
            token_limit = max(0, int(managed_tokens_override))
        except (ValueError, TypeError):
            token_limit = pricing_conf.managed_key_tokens if pricing_conf else 0
    else:
        token_limit = pricing_conf.managed_key_tokens if pricing_conf else 0

    # Reject a 0-token grant. Such a key is unusable — resolve_for_call
    # hard-blocks as soon as the managed quota is exhausted, so the company
    # would receive a key that can never make a single call. The UI blocks this
    # too; this guard covers direct API callers and an unset pricing config.
    if token_limit <= 0:
        return Response(
            {'status': 'error',
             'message': 'Token amount must be greater than 0 — a key with 0 tokens cannot make any calls.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Compute valid_until from duration_months (or from renewal_period default)
    now = timezone.now()
    if duration_months > 0:
        # Approximate: 30 days per month
        valid_until = now + _td(days=duration_months * 30)
    elif renewal_period == 'monthly':
        valid_until = now + _td(days=30)
    elif renewal_period == 'yearly':
        valid_until = now + _td(days=365)
    else:
        valid_until = None  # one-time, never expires

    # next reset = reset_interval_days from now (only when renewal active)
    next_reset_at = (now + _td(days=reset_interval_days)) if renewal_period != 'none' else None

    with transaction.atomic():
        key, _created = CompanyAPIKey.objects.get_or_create(
            company=company, agent_name=agent_name, mode='managed',
            defaults={'provider': provider, 'encrypted_key': ''},
        )
        # Capture the previous reset schedule BEFORE overwriting it, so we can
        # tell a genuine schedule change from a plain key re-issue below.
        prev_renewal_period = None if _created else key.renewal_period
        prev_interval_days = None if _created else (getattr(key, 'reset_interval_days', 7) or 7)
        key.provider = provider
        key.status = 'active'
        key.set_plaintext_key(api_key)
        key.assigned_by = request.user
        key.renewal_period = renewal_period
        key.valid_until = valid_until
        key.tokens_per_period = token_limit
        key.reset_interval_days = reset_interval_days
        key.save()

        # Record the lifecycle event. `_created` is only True the very first
        # time this (company, agent) ever gets a managed key row; every later
        # assignment overwrites that same row and counts as a renewal.
        from core.api_key_service import record_key_event
        record_key_event(
            company, agent_name,
            'assigned' if _created else 'renewed',
            key=key, actor=request.user,
        )

        # Set managed token quota on the AgentTokenQuota row
        from core.api_key_service import _ensure_quota
        quota = _ensure_quota(company, agent_name)
        quota_update = {'managed_included_tokens': token_limit}
        if reset_tokens:
            quota_update['managed_used_tokens'] = 0
            quota_update['managed_notified_80pct'] = False
            quota_update['managed_notified_90pct'] = False
            quota_update['managed_notified_100pct'] = False
        # Only re-anchor the reset clock when it genuinely changes. Overwriting
        # it on every re-issue pushed next_reset_at to now+interval each time an
        # admin re-assigned or renewed a key, which desynced it from the last
        # actual reset (e.g. a 7-day key last reset Aug 18 showing next reset
        # Sep 1 instead of Aug 25). Re-anchor when: the quota has no schedule
        # yet, the renewal/interval changed, renewal was turned off, or the
        # admin explicitly asked to reset the token counters.
        schedule_changed = (
            prev_renewal_period != renewal_period
            or prev_interval_days != reset_interval_days
        )
        if (
            next_reset_at is None
            or quota.next_reset_at is None
            or schedule_changed
            or reset_tokens
        ):
            quota_update['next_reset_at'] = next_reset_at
        # Zeroing the counters IS a reset, so stamp it as one. Without this the
        # UI kept showing a stale "Last reset" (or "Not yet reset") from before
        # the key was re-issued, while the next reset had already moved on.
        if reset_tokens:
            quota_update['last_reset_at'] = now
        AgentTokenQuota.objects.filter(pk=quota.pk).update(**quota_update)

        # Record the reset in the queryable history too, so the reset-log pages
        # show this cycle instead of jumping from an old date to the next one.
        if reset_tokens:
            try:
                from core.models import WeeklyResetLog
                WeeklyResetLog.objects.create(
                    company=company,
                    agent_name=agent_name,
                    reset_at=now,
                    tokens_used_before_reset=quota.managed_used_tokens or 0,
                    new_included_limit=token_limit,
                    next_reset_at=quota_update.get('next_reset_at', quota.next_reset_at),
                )
            except Exception as exc:
                logger.warning("Failed to write WeeklyResetLog on assign: %s", exc)

        approved_req = None
        if request_id:
            try:
                req = KeyRequest.objects.get(pk=request_id, company=company, agent_name=agent_name)
                # Use key_assigned for the new payment flow; approved for legacy direct assign
                req.status = 'key_assigned' if req.status in ('payment_pending', 'payment_received') else 'approved'
                req.resolved_by = request.user
                req.resolved_at = timezone.now()
                req.linked_key_id = key.id
                req.save()
                approved_req = req
            except KeyRequest.DoesNotExist:
                pass
        else:
            # Direct admin assignment (no request) — create a paper-trail record so it
            # appears in the requests tab with status key_assigned.
            approved_req = KeyRequest.objects.create(
                company=company,
                agent_name=agent_name,
                provider=provider,
                requested_by=None,
                resolved_by=request.user,
                resolved_at=timezone.now(),
                status='key_assigned',
                linked_key_id=key.id,
            )

    # Notify the requester — outside the transaction so a notification failure
    # can never roll back the key assignment.
    if approved_req and approved_req.requested_by:
        from project_manager_agent.models import PMNotification
        from core.models import CompanyUser
        for cu in CompanyUser.objects.filter(company=company, is_active=True):
            try:
                PMNotification.objects.create(
                    company_user=cu,
                    notification_type='custom',
                    severity='info',
                    title=f"Key assigned — {key.get_agent_name_display()}",
                    message=(
                        f"Your managed {key.get_provider_display()} key for "
                        f"{key.get_agent_name_display()} has been assigned and is now active."
                    ),
                )
            except Exception as exc:
                logger.warning("PMNotification failed on key assign: %s", exc)

    return Response({'status': 'success', 'key': _serialize_admin_key(key)})


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def revoke_key(request, key_id):
    """Revoke (soft) any key — managed or BYOK. Sets status='revoked'.

    Body: { keep_history?: bool }
      keep_history=True  (default) — preserve AgentTokenQuota + KeyRequest history.
      keep_history=False            — delete KeyRequests, all keys, and quota for this agent.
    """
    keep_history = request.data.get('keep_history', True)
    if isinstance(keep_history, str):
        keep_history = keep_history.lower() not in ('false', '0', 'no')

    try:
        key = CompanyAPIKey.objects.get(pk=key_id)
    except CompanyAPIKey.DoesNotExist:
        return Response({'status': 'error', 'message': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

    was_managed_active = key.mode == 'managed' and key.status == 'active'
    company = key.company
    agent_name = key.agent_name

    with transaction.atomic():
        if not keep_history:
            # Delete KeyRequest first (FK to CompanyAPIKey via linked_key_id)
            KeyRequest.objects.filter(company=company, agent_name=agent_name).delete()
            CompanyAPIKey.objects.filter(company=company, agent_name=agent_name).delete()
            from core.models import AgentTokenQuota, KeyEventLog
            AgentTokenQuota.objects.filter(company=company, agent_name=agent_name).delete()
            # Admin asked for a clean wipe — the event history goes too.
            KeyEventLog.objects.filter(company=company, agent_name=agent_name).delete()
        else:
            from core.api_key_service import record_key_event
            record_key_event(company, agent_name, 'revoked', key=key, actor=request.user)
            key.status = 'revoked'
            key.save(update_fields=['status', 'updated_at'])

            if was_managed_active:
                for req in KeyRequest.objects.filter(
                    company=company, agent_name=agent_name, status__in=['approved', 'key_assigned']
                ):
                    req.status = 'revoked'
                    req.save(update_fields=['status', 'updated_at'])

    if was_managed_active:
        try:
            from core.models import CompanyUser
            from project_manager_agent.models import PMNotification
            for cu in CompanyUser.objects.filter(company=company, is_active=True):
                PMNotification.objects.create(
                    company_user=cu,
                    notification_type='custom',
                    severity='critical',
                    title=f"Managed key removed — {key.get_agent_name_display()}",
                    message=(
                        f"The admin has removed the managed {key.get_provider_display()} key "
                        f"for {key.get_agent_name_display()}. "
                        f"Add your own API key (BYOK) or request a new managed key to continue using this agent."
                    ),
                )
        except Exception as exc:
            logger.warning("Failed to notify company on key revoke: %s", exc)

    return Response({'status': 'success', 'history_kept': keep_history})


# ----------------------------------------------------------------------------
# Pricing
# ----------------------------------------------------------------------------

def _serialize_pricing(p: AdminPricingConfig):
    monthly = float(p.monthly_flat_usd)
    svc = float(p.service_charge_usd)
    monthly_discount_pct = float(p.monthly_discount_pct)
    monthly_full = monthly + svc
    monthly_discounted = round(monthly_full * (1 - monthly_discount_pct / 100), 2)
    monthly_saving = round(monthly_full - monthly_discounted, 2)
    return {
        'agent_name': p.agent_name,
        'agent_label': p.get_agent_name_display(),
        'monthly_flat_usd': str(p.monthly_flat_usd),
        'service_charge_usd': str(p.service_charge_usd),
        'free_tokens_on_purchase': p.free_tokens_on_purchase,
        'managed_key_tokens': p.managed_key_tokens,
        'daily_free_tokens': p.daily_free_tokens,
        'yearly_discount_pct': str(p.yearly_discount_pct),
        'monthly_discount_pct': str(p.monthly_discount_pct),
        # Pre-calculated for the UI
        'monthly_total_usd': monthly_full,
        'monthly_discounted_usd': monthly_discounted,
        'monthly_saving_usd': monthly_saving,
        'updated_by': p.updated_by.username if p.updated_by else None,
        'updated_at': p.updated_at.isoformat(),
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def list_pricing(request):
    """Return pricing for every agent. Auto-creates missing rows so the UI
    always has one row per agent to edit."""
    rows = []
    for agent_name, _ in AGENT_CHOICES:
        p, _ = AdminPricingConfig.objects.get_or_create(agent_name=agent_name)
        rows.append(_serialize_pricing(p))
    return Response({'status': 'success', 'pricing': rows})


@api_view(['PUT'])
@permission_classes([IsAuthenticated, IsAdmin])
def update_pricing(request, agent_name):
    if agent_name not in VALID_AGENTS:
        return Response({'status': 'error', 'message': 'Invalid agent'}, status=status.HTTP_400_BAD_REQUEST)
    p, _ = AdminPricingConfig.objects.get_or_create(agent_name=agent_name)
    try:
        old_free_tokens = p.free_tokens_on_purchase
        if 'monthly_flat_usd' in request.data:
            p.monthly_flat_usd = request.data['monthly_flat_usd']
        if 'service_charge_usd' in request.data:
            p.service_charge_usd = request.data['service_charge_usd']
        if 'free_tokens_on_purchase' in request.data:
            p.free_tokens_on_purchase = int(request.data['free_tokens_on_purchase'])
        if 'managed_key_tokens' in request.data:
            p.managed_key_tokens = int(request.data['managed_key_tokens'])
        if 'daily_free_tokens' in request.data:
            daily = int(request.data['daily_free_tokens'])
            if daily < 0:
                raise ValueError("daily_free_tokens can't be negative")
            p.daily_free_tokens = daily
        if 'yearly_discount_pct' in request.data:
            val = float(request.data['yearly_discount_pct'])
            if not (0 <= val <= 100):
                raise ValueError("yearly_discount_pct must be between 0 and 100")
            p.yearly_discount_pct = val
        if 'monthly_discount_pct' in request.data:
            val = float(request.data['monthly_discount_pct'])
            if not (0 <= val <= 100):
                raise ValueError("monthly_discount_pct must be between 0 and 100")
            p.monthly_discount_pct = val
    except (TypeError, ValueError) as exc:
        return Response({'status': 'error', 'message': f'Bad numeric value: {exc}'},
                        status=status.HTTP_400_BAD_REQUEST)
    p.updated_by = request.user
    p.save()

    # A new free allowance is for new purchases (27 Nov 2026). Saving it used to overwrite every company's
    # allowance for the agent, the ones an admin had raised by hand too. Existing companies change only when the
    # admin asks for it.
    applied = 0
    if p.free_tokens_on_purchase != old_free_tokens and str(request.data.get('apply_to_existing', '')).lower() in ('1', 'true', 'yes'):
        from core.models import AgentTokenQuota
        applied = AgentTokenQuota.objects.filter(agent_name=agent_name).update(
            included_tokens=p.free_tokens_on_purchase
        )

    return Response({'status': 'success', 'pricing': _serialize_pricing(p), 'applied_to_existing': applied})


# ----------------------------------------------------------------------------
# Quotas
# ----------------------------------------------------------------------------

def _serialize_quota_admin(q: AgentTokenQuota):
    provider_breakdown = {
        row.provider: row.used_tokens
        for row in q.provider_usage.all()
    }
    # For historical usage before AgentProviderUsage existed, fall back to
    # default_provider so admin can still see which model this agent uses.
    default_provider = AGENT_DEFAULT_PROVIDER.get(q.agent_name, 'openai')
    if not provider_breakdown and q.used_tokens > 0:
        provider_breakdown = {default_provider: q.used_tokens}
    else:
        untracked = q.used_tokens - sum(provider_breakdown.values())
        if untracked > 0:
            provider_breakdown[default_provider] = provider_breakdown.get(default_provider, 0) + untracked
    return {
        'id': q.id,
        'company_id': q.company_id,
        'company_name': q.company.name,
        'agent_name': q.agent_name,
        'agent_label': q.get_agent_name_display(),
        'included_tokens': q.included_tokens,
        'used_tokens': min(q.used_tokens, q.included_tokens),
        'remaining': q.remaining,
        'is_exhausted': q.is_exhausted,
        'byok_tokens_info': q.byok_tokens_info,
        'managed_included_tokens': q.managed_included_tokens,
        'managed_used_tokens': min(q.managed_used_tokens, q.managed_included_tokens) if q.managed_included_tokens > 0 else q.managed_used_tokens,
        'managed_is_exhausted': q.managed_included_tokens > 0 and q.managed_used_tokens >= q.managed_included_tokens,
        'provider_breakdown': {p: min(t, q.included_tokens) for p, t in provider_breakdown.items()},
        'default_provider': default_provider,
        'updated_at': q.updated_at.isoformat(),
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def list_quotas(request):
    from django.db.models import OuterRef, Exists
    active_purchase_sq = CompanyModulePurchase.objects.filter(
        company_id=OuterRef('company_id'),
        module_name=OuterRef('agent_name'),
        status='active',
    )
    qs = (
        AgentTokenQuota.objects
        .select_related('company')
        .prefetch_related('provider_usage')
        .annotate(has_active_purchase=Exists(active_purchase_sq))
        .filter(has_active_purchase=True)
        .order_by('-updated_at')
    )
    search = request.GET.get('search')
    if search:
        qs = qs.filter(company__name__icontains=search)
    agent = request.GET.get('agent_name')
    if agent:
        qs = qs.filter(agent_name=agent)

    page = int(request.GET.get('page', 1))
    limit = min(int(request.GET.get('limit', 50)), 200)
    total = qs.count()
    start = (page - 1) * limit
    items = list(qs[start:start + limit])

    # Build (company_id, agent_name) -> managed key status map in one query
    pairs = [(q.company_id, q.agent_name) for q in items]
    managed_status_map = {}
    if pairs:
        from django.db.models import Q as DQ
        q_filter = DQ()
        for cid, an in pairs:
            q_filter |= DQ(company_id=cid, agent_name=an)
        for k in CompanyAPIKey.objects.filter(q_filter, mode='managed').only('company_id', 'agent_name', 'status'):
            managed_status_map[(k.company_id, k.agent_name)] = k.status

    def _serialize_with_key_status(q):
        data = _serialize_quota_admin(q)
        data['managed_key_status'] = managed_status_map.get((q.company_id, q.agent_name))
        return data

    return Response({
        'status': 'success',
        'total': total,
        'page': page,
        'limit': limit,
        'quotas': [_serialize_with_key_status(q) for q in items],
    })


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, IsAdmin])
def adjust_quota(request, quota_id):
    """Manually adjust a quota. Supports:
      - action='reset' → used_tokens=0
      - action='set_included' → included_tokens=value
      - action='add_tokens' → included_tokens += value
    """
    try:
        q = AgentTokenQuota.objects.get(pk=quota_id)
    except AgentTokenQuota.DoesNotExist:
        return Response({'status': 'error', 'message': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

    action = (request.data.get('action') or '').strip()
    try:
        if action == 'reset':
            q.used_tokens = 0
            q.notified_80pct = False
            q.notified_90pct = False
            q.notified_100pct = False
        elif action == 'set_included':
            q.included_tokens = int(request.data.get('value'))
        elif action == 'add_tokens':
            q.included_tokens = max(0, q.included_tokens + int(request.data.get('value')))
        elif action == 'set_managed':
            new_tokens = max(0, int(request.data.get('value')))
            q.managed_included_tokens = new_tokens
            q.managed_notified_80pct = False
            q.managed_notified_90pct = False
            q.managed_notified_100pct = False
            # Sync to key so next weekly reset uses the new value
            CompanyAPIKey.objects.filter(
                company=q.company,
                agent_name=q.agent_name,
                mode='managed',
                status='active',
            ).update(tokens_per_period=new_tokens)
        elif action == 'reset_managed':
            q.managed_used_tokens = 0
            q.managed_notified_80pct = False
            q.managed_notified_90pct = False
            q.managed_notified_100pct = False
        else:
            return Response({'status': 'error', 'message': 'Invalid action'},
                            status=status.HTTP_400_BAD_REQUEST)
    except (TypeError, ValueError):
        return Response({'status': 'error', 'message': 'Bad numeric value'},
                        status=status.HTTP_400_BAD_REQUEST)
    q.save()
    return Response({'status': 'success', 'quota': _serialize_quota_admin(q)})


# ----------------------------------------------------------------------------
# Key Requests
# ----------------------------------------------------------------------------

def _serialize_request_admin(r: KeyRequest, revoked_keys: dict = None, linked_key_statuses: dict = None):
    # was_assigned: True when status='revoked' but resolved_at is set, meaning this
    # record was once key_assigned/approved and was later revoked.  The frontend
    # splits it into two timeline nodes: one "Assigned" and one "Revoked".
    # revoked_at comes from updated_at (set by individual .save() in revoke_key).
    was_assigned = r.status == 'revoked' and r.resolved_at is not None
    return {
        'id': r.id,
        'company_id': r.company_id,
        'company_name': r.company.name,
        'agent_name': r.agent_name,
        'agent_label': r.get_agent_name_display(),
        'provider': r.provider,
        'status': r.status,
        'preferred_duration': r.preferred_duration,
        'is_renewal': r.is_renewal,
        'was_assigned': was_assigned,
        'revoked_at': r.updated_at.isoformat() if was_assigned else None,
        'note': r.note,
        'admin_note': r.admin_note,
        'requested_by': r.requested_by.email if r.requested_by else None,
        'resolved_by': r.resolved_by.username if r.resolved_by else None,
        'created_at': r.created_at.isoformat(),
        'resolved_at': r.resolved_at.isoformat() if r.resolved_at else None,
        'key_cost_snapshot': float(r.key_cost_snapshot) if r.key_cost_snapshot is not None else None,
        'service_charge_snapshot': float(r.service_charge_snapshot) if r.service_charge_snapshot is not None else None,
        'discount_pct_snapshot': float(r.discount_pct_snapshot) if r.discount_pct_snapshot is not None else 0,
        'amount_paid': float(r.amount_paid) if r.amount_paid is not None else None,
        'paid_at': r.paid_at.isoformat() if r.paid_at else None,
        # linked_key_id lets the timeline collapse repeated "Key Expired" nodes
        # (several requests can reference the SAME key — one expiry, not many).
        'linked_key_id': r.linked_key_id,
        'linked_key_status': (linked_key_statuses or {}).get(r.linked_key_id, {}).get('status') if r.linked_key_id else None,
        'linked_key_valid_until': (linked_key_statuses or {}).get(r.linked_key_id, {}).get('valid_until') if r.linked_key_id else None,
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def list_requests(request):
    from django.db.models import OuterRef, Exists
    active_purchase_sq = CompanyModulePurchase.objects.filter(
        company_id=OuterRef('company_id'),
        module_name=OuterRef('agent_name'),
        status='active',
    )
    qs = (
        KeyRequest.objects
        .select_related('company', 'requested_by', 'resolved_by')
        .annotate(has_active_purchase=Exists(active_purchase_sq))
        .filter(has_active_purchase=True)
        .order_by('-created_at')
    )
    status_filter = request.GET.get('status')
    if status_filter:
        qs = qs.filter(status=status_filter)
    search = request.GET.get('search')
    if search:
        qs = qs.filter(company__name__icontains=search)

    page = int(request.GET.get('page', 1))
    limit = min(int(request.GET.get('limit', 50)), 200)
    total = qs.count()
    start = (page - 1) * limit
    items = list(qs[start:start + limit])

    # Bulk-fetch linked key statuses and valid_until
    linked_key_ids = [r.linked_key_id for r in items if r.linked_key_id]
    linked_key_statuses = {}
    if linked_key_ids:
        for pk, st, vu in CompanyAPIKey.objects.filter(pk__in=linked_key_ids).values_list('pk', 'status', 'valid_until'):
            linked_key_statuses[pk] = {'status': st, 'valid_until': vu.isoformat() if vu else None}

    return Response({
        'status': 'success',
        'total': total,
        'page': page,
        'limit': limit,
        'requests': [_serialize_request_admin(r, linked_key_statuses=linked_key_statuses) for r in items],
    })



def _sync_global_pricing(agent_name, key_cost, service_charge, discount_pct, user):
    """Write a per-request price back to the agent's GLOBAL pricing config.

    Only called when the admin explicitly ticks "also save as global pricing" —
    this changes the default every other company will be quoted, so it must
    never happen implicitly. Returns True when a row was written.
    """
    import logging
    _log = logging.getLogger(__name__)
    try:
        conf, _created = AdminPricingConfig.objects.get_or_create(agent_name=agent_name)
        conf.monthly_flat_usd = key_cost
        conf.service_charge_usd = service_charge
        conf.monthly_discount_pct = discount_pct
        conf.updated_by = user
        conf.save()
        return True
    except Exception as exc:
        _log.warning("Failed to sync global pricing for %s: %s", agent_name, exc)
        return False


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def approve_key_request(request, request_id):
    """Admin approves a KeyRequest and sets the price.

    Body: { key_cost, service_charge, admin_note? }
    Sets status='payment_pending', snapshots prices, notifies company via
    PMNotification + email: "pay $X to get your key".
    Does NOT assign the key yet — that happens after payment_received.
    """
    try:
        req = KeyRequest.objects.select_related('company', 'requested_by').get(pk=request_id)
    except KeyRequest.DoesNotExist:
        return Response({'status': 'error', 'message': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

    if req.status != 'pending':
        return Response({'status': 'error', 'message': f'Request is already {req.status}'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        key_cost = float(request.data.get('key_cost', 0) or 0)
        service_charge = float(request.data.get('service_charge', 0) or 0)
        discount_pct = min(100, max(0, float(request.data.get('discount_pct', 0) or 0)))
    except (TypeError, ValueError):
        return Response({'status': 'error', 'message': 'Invalid price values'}, status=status.HTTP_400_BAD_REQUEST)

    admin_note = (request.data.get('admin_note') or '').strip()
    total_due = round(key_cost + service_charge, 2)

    req.status = 'payment_pending'
    req.key_cost_snapshot = key_cost
    req.service_charge_snapshot = service_charge
    req.discount_pct_snapshot = discount_pct
    req.resolved_by = request.user
    req.resolved_at = timezone.now()
    if admin_note:
        req.admin_note = admin_note
    req.save()

    # Optionally push this price into the agent's global pricing config.
    pricing_synced = False
    if str(request.data.get('sync_global_pricing', '')).lower() in ('1', 'true', 'yes'):
        pricing_synced = _sync_global_pricing(
            req.agent_name, key_cost, service_charge, discount_pct, request.user)

    agent_label = req.get_agent_name_display()
    amount_str = f"${total_due:.2f}" if total_due > 0 else "no charge"

    # PMNotification to all company users
    try:
        from core.models import CompanyUser
        from project_manager_agent.models import PMNotification
        for cu in CompanyUser.objects.filter(company=req.company, is_active=True):
            PMNotification.objects.create(
                company_user=cu,
                notification_type='custom',
                severity='info',
                title=f"Key request approved — {agent_label}",
                message=(
                    f"Your request for a managed key for {agent_label} has been approved. "
                    f"Amount due: {amount_str} (key cost: ${key_cost:.2f} + service charge: ${service_charge:.2f}). "
                    f"Please confirm your payment to receive the key."
                ),
            )
    except Exception as exc:
        logger.warning("PMNotification failed on approve: %s", exc)

    # Email to requester
    try:
        from core.email_service import EmailService
        email_svc = EmailService()
        requester_email = req.requested_by.email if req.requested_by else None
        if requester_email:
            email_svc.send_email(
                recipient=requester_email,
                subject=f"[AIEmployee] Key request approved — {agent_label}",
                message_text=(
                    f"Hi,\n\n"
                    f"Your request for a managed {req.provider.upper()} key for {agent_label} has been approved.\n\n"
                    f"Amount due: {amount_str}\n"
                    f"  - Key cost: ${key_cost:.2f}\n"
                    f"  - Service charge: ${service_charge:.2f}\n\n"
                    f"Please log in and confirm your payment to receive the key.\n\n"
                    f"{'Admin note: ' + admin_note if admin_note else ''}"
                ),
            )
    except Exception as exc:
        logger.warning("Email failed on approve: %s", exc)

    return Response({
        'status': 'success',
        'request': _serialize_request_admin(req),
        'global_pricing_updated': pricing_synced,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def reject_request(request, request_id):
    try:
        req = KeyRequest.objects.get(pk=request_id)
    except KeyRequest.DoesNotExist:
        return Response({'status': 'error', 'message': 'Not found'}, status=status.HTTP_404_NOT_FOUND)
    req.status = 'rejected'
    req.resolved_by = request.user
    req.resolved_at = timezone.now()
    req.admin_note = (request.data.get('admin_note') or '').strip()
    req.save()

    if req.requested_by:
        from core.notification_utils import notify_company_user
        notify_company_user(
            req.requested_by,
            title=f"Managed key request rejected — {req.get_agent_name_display()}",
            message=(
                (req.admin_note or 'Your request was rejected by the admin. '
                 'You can still add your own BYOK key to continue using this agent.')
            ),
            action_url='/company/settings/api-keys',
            notification_type='key_request_rejected',
        )

    return Response({'status': 'success', 'request': _serialize_request_admin(req)})


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def edit_key_request(request, request_id):
    """Edit a key request's pricing / duration / admin note BEFORE the company
    pays. Allowed only while status is 'pending' or 'payment_pending' — once
    payment is received or the key is assigned the request is locked.

    Body (all optional): { key_cost, service_charge, discount_pct,
                           preferred_duration, admin_note }
    When the request is already payment_pending and the price changes, the
    company is re-notified of the new amount due.
    """
    try:
        req = KeyRequest.objects.select_related('company', 'requested_by').get(pk=request_id)
    except KeyRequest.DoesNotExist:
        return Response({'status': 'error', 'message': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

    if req.status not in ('pending', 'payment_pending'):
        return Response(
            {'status': 'error', 'message': f'This request can no longer be edited (status: {req.status}).'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    data = request.data or {}
    changed_price = False
    try:
        if 'key_cost' in data:
            req.key_cost_snapshot = max(0, float(data.get('key_cost') or 0)); changed_price = True
        if 'service_charge' in data:
            req.service_charge_snapshot = max(0, float(data.get('service_charge') or 0)); changed_price = True
        if 'discount_pct' in data:
            req.discount_pct_snapshot = min(100, max(0, float(data.get('discount_pct') or 0))); changed_price = True
    except (TypeError, ValueError):
        return Response({'status': 'error', 'message': 'Invalid price values'}, status=status.HTTP_400_BAD_REQUEST)

    if 'preferred_duration' in data:
        pd = (data.get('preferred_duration') or 'monthly').strip()
        req.preferred_duration = pd if pd in ('monthly', 'yearly') else 'monthly'
    if 'admin_note' in data:
        req.admin_note = (data.get('admin_note') or '').strip()

    req.resolved_by = request.user
    req.save()

    # Optionally push this price into the agent's global pricing config.
    pricing_synced = False
    if changed_price and str(request.data.get('sync_global_pricing', '')).lower() in ('1', 'true', 'yes'):
        pricing_synced = _sync_global_pricing(
            req.agent_name,
            req.key_cost_snapshot or 0,
            req.service_charge_snapshot or 0,
            req.discount_pct_snapshot or 0,
            request.user,
        )

    # If a price was changed on an already-approved (payment_pending) request,
    # tell the company the amount due changed so they pay the right amount.
    if changed_price and req.status == 'payment_pending':
        total_due = round((req.key_cost_snapshot or 0) + (req.service_charge_snapshot or 0), 2)
        agent_label = req.get_agent_name_display()
        try:
            from core.models import CompanyUser
            from project_manager_agent.models import PMNotification
            for cu in CompanyUser.objects.filter(company=req.company, is_active=True):
                PMNotification.objects.create(
                    company_user=cu,
                    notification_type='custom',
                    severity='info',
                    title=f"Updated amount due — {agent_label}",
                    message=(
                        f"The admin updated your managed-key request for {agent_label}. "
                        f"New amount due: ${total_due:.2f} "
                        f"(key cost: ${float(req.key_cost_snapshot or 0):.2f} + "
                        f"service charge: ${float(req.service_charge_snapshot or 0):.2f})."
                    ),
                )
        except Exception as exc:
            logger.warning("PMNotification failed on edit_key_request: %s", exc)

    return Response({
        'status': 'success',
        'request': _serialize_request_admin(req),
        'global_pricing_updated': pricing_synced,
    })


# ----------------------------------------------------------------------------
# Overview — single call that feeds the whole dashboard
# ----------------------------------------------------------------------------

# ----------------------------------------------------------------------------
# Platform keys (the shared "free tokens" keys)
# ----------------------------------------------------------------------------

def _serialize_platform(p: PlatformAPIKey):
    is_active = p.status == 'active' and bool(p.encrypted_key)
    return {
        'id': p.id,
        'provider': p.provider,
        'provider_label': p.get_provider_display(),
        'masked': p.masked_display if is_active else '',
        'status': p.status,
        'updated_by': p.updated_by.username if p.updated_by else None,
        'updated_at': p.updated_at.isoformat(),
        'configured': is_active,
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def list_platform_keys(request):
    """Return one row per provider (auto-creates stubs so UI always has
    all providers to configure)."""
    rows = []
    for provider, _ in PROVIDER_CHOICES:
        p = PlatformAPIKey.objects.filter(provider=provider).first()
        if not p:
            rows.append({
                'id': None, 'provider': provider,
                'provider_label': dict(PROVIDER_CHOICES)[provider],
                'masked': '', 'status': 'active',
                'updated_by': None, 'updated_at': None, 'configured': False,
            })
        else:
            rows.append(_serialize_platform(p))
    return Response({'status': 'success', 'platform_keys': rows})


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def upsert_platform_key(request):
    """Set/replace the platform key for one provider. Body: { provider, api_key }."""
    provider = (request.data.get('provider') or '').strip()
    api_key = (request.data.get('api_key') or '').strip()
    if provider not in VALID_PROVIDERS:
        return Response({'status': 'error', 'message': 'Invalid provider'},
                        status=status.HTTP_400_BAD_REQUEST)
    if len(api_key) < 10:
        return Response({'status': 'error', 'message': 'API key looks too short'},
                        status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        p, _ = PlatformAPIKey.objects.get_or_create(provider=provider)
        p.set_plaintext_key(api_key)
        p.status = 'active'
        p.updated_by = request.user
        p.save()
    return Response({'status': 'success', 'platform_key': _serialize_platform(p)})


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def revoke_platform_key(request, provider):
    try:
        p = PlatformAPIKey.objects.get(provider=provider)
    except PlatformAPIKey.DoesNotExist:
        return Response({'status': 'error', 'message': 'Not found'},
                        status=status.HTTP_404_NOT_FOUND)
    p.status = 'revoked'
    p.encrypted_key = ''
    p.save(update_fields=['status', 'encrypted_key', 'updated_at'])
    return Response({'status': 'success'})


# ----------------------------------------------------------------------------
# Company picker (for admin key-assign modal)
# ----------------------------------------------------------------------------

@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def list_companies_simple(request):
    """Lightweight company picker for the admin UI. Optional ?search=."""
    qs = Company.objects.order_by('name')
    search = request.GET.get('search')
    if search:
        qs = qs.filter(name__icontains=search)
    rows = [{'id': c.id, 'name': c.name, 'email': c.email} for c in qs[:100]]
    return Response({'status': 'success', 'companies': rows})


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def admin_ai_spend(request):
    """The platform's AI spend in dollars this month: by provider, company, agent and day (core/ai_spend.py,
    22 Nov 2026)."""
    from core.ai_spend import platform_report
    return Response({'status': 'success', 'data': platform_report()})


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def admin_overview(request):
    """Top-level stats for the admin dashboard landing."""
    from django.db.models import F, Sum
    agg = AgentTokenQuota.objects.aggregate(
        total_included=Sum('included_tokens'),
        total_used=Sum('used_tokens'),
        total_byok_info=Sum('byok_tokens_info'),
        total_managed_included=Sum('managed_included_tokens'),
        total_managed_used=Sum('managed_used_tokens'),
    )
    # Per-provider aggregate across all companies.
    # AgentProviderUsage only tracks tokens from when per-provider logging was added;
    # attribute the per-agent gap (used_tokens minus tracked sum) to each agent's
    # default provider so the ledger sums to the real total. Two queries only.
    provider_totals = {
        row['provider']: row['total']
        for row in AgentProviderUsage.objects.values('provider').annotate(total=Sum('used_tokens'))
    }
    # Per-agent: total used vs total tracked
    agent_used = {
        row['agent_name']: row['total']
        for row in AgentTokenQuota.objects.values('agent_name').annotate(total=Sum('used_tokens'))
    }
    agent_tracked = {
        row['quota__agent_name']: row['total']
        for row in AgentProviderUsage.objects.values('quota__agent_name').annotate(total=Sum('used_tokens'))
    }
    for agent_name, used in agent_used.items():
        gap = (used or 0) - (agent_tracked.get(agent_name) or 0)
        if gap > 0:
            default_p = AGENT_DEFAULT_PROVIDER.get(agent_name, 'openai')
            provider_totals[default_p] = provider_totals.get(default_p, 0) + gap
    stats = {
        'total_companies': Company.objects.count(),
        'total_purchases': CompanyModulePurchase.objects.filter(status='active').count(),
        'total_keys': CompanyAPIKey.objects.filter(status='active').count(),
        'managed_keys': CompanyAPIKey.objects.filter(status='active', mode='managed').count(),
        'byok_keys': CompanyAPIKey.objects.filter(status='active', mode='byok').count(),
        'platform_keys_configured': PlatformAPIKey.objects.filter(status='active').exclude(encrypted_key='').count(),
        'pending_requests': KeyRequest.objects.filter(status__in=['pending', 'payment_received']).count(),
        'exhausted_quotas': AgentTokenQuota.objects.filter(
            included_tokens__gt=0,
            used_tokens__gte=F('included_tokens'),
        ).count(),
        'exhausted_managed_quotas': AgentTokenQuota.objects.filter(
            managed_included_tokens__gt=0,
            managed_used_tokens__gte=F('managed_included_tokens'),
        ).count(),
        'total_included_tokens': agg['total_included'] or 0,
        'total_used_tokens': agg['total_used'] or 0,
        'total_managed_included_tokens': agg['total_managed_included'] or 0,
        'total_managed_used_tokens': agg['total_managed_used'] or 0,
        'total_byok_info_tokens': agg['total_byok_info'] or 0,
        'provider_totals': provider_totals,
    }
    return Response({'status': 'success', 'stats': stats})


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def weekly_reset_logs(request):
    """History of weekly managed-token resets.

    Query params (all optional):
      company_id   — filter to one company
      agent_name   — filter to one agent
      page, page_size — pagination (defaults 1 / 25, max 100)

    Returns newest-first log rows with company/agent labels.
    """
    from django.db.models import OuterRef, Exists

    qs = WeeklyResetLog.objects.select_related('company').all()

    company_id = request.query_params.get('company_id')
    if company_id:
        qs = qs.filter(company_id=company_id)
    agent_name = (request.query_params.get('agent_name') or '').strip()
    if agent_name:
        qs = qs.filter(agent_name=agent_name)

    try:
        page = max(int(request.query_params.get('page', 1)), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(max(int(request.query_params.get('page_size', 25)), 1), 100)
    except (TypeError, ValueError):
        page_size = 25

    total = qs.count()
    start = (page - 1) * page_size
    rows = list(qs[start:start + page_size])

    agent_labels = dict(AGENT_CHOICES)
    # Live next-reset per (company, agent). A log row's stored next_reset_at is
    # a snapshot from that moment and goes stale when the interval changes or
    # the key is re-assigned, so the column shows the CURRENT schedule and
    # keeps the snapshot as a tooltip.
    live_next = {
        (q.company_id, q.agent_name): q.next_reset_at
        for q in AgentTokenQuota.objects.filter(next_reset_at__isnull=False)
    }
    logs = [{
        'id': r.id,
        'company_id': r.company_id,
        'company_name': r.company.name if r.company_id else '',
        'agent_name': r.agent_name,
        'agent_label': agent_labels.get(r.agent_name, r.agent_name),
        'reset_at': r.reset_at.isoformat() if r.reset_at else None,
        'tokens_used_before_reset': r.tokens_used_before_reset,
        'new_included_limit': r.new_included_limit,
        'next_reset_at': (live_next[(r.company_id, r.agent_name)].isoformat()
                          if live_next.get((r.company_id, r.agent_name)) else None),
        'next_reset_at_then': r.next_reset_at.isoformat() if r.next_reset_at else None,
    } for r in rows]

    # Upcoming resets — active managed keys with a recurring reset scheduled.
    # Lets the UI show "next reset: <date>" even before any reset has happened.
    # Include expired keys alongside active ones. An expired key's reset never
    # fires (run_due_token_resets only acts on status='active'), so dropping it
    # from this list made the row silently vanish with no explanation of why the
    # schedule had stalled. It is surfaced with is_expired so the UI can badge it.
    #
    # Agents whose PURCHASE has lapsed are excluded outright — the company no
    # longer owns the agent, so there is no schedule to speak of. (Distinct from
    # an expired key, where the agent is still owned.) Admin keeps the full
    # history table below; only the forward-looking list is scoped to owned agents.
    _admin_active_purchase_sq = CompanyModulePurchase.objects.filter(
        company_id=OuterRef('company_id'),
        module_name=OuterRef('agent_name'),
        status='active',
    )
    up_keys = (
        CompanyAPIKey.objects
        .filter(mode='managed', status__in=('active', 'expired'))
        .exclude(renewal_period='none')
        .annotate(has_active_purchase=Exists(_admin_active_purchase_sq))
        .filter(has_active_purchase=True)
        .select_related('company')
    )
    if company_id:
        up_keys = up_keys.filter(company_id=company_id)
    if agent_name:
        up_keys = up_keys.filter(agent_name=agent_name)

    quota_next = {}
    # Fallback "last reset" straight off the quota row, for resets applied
    # before WeeklyResetLog existed (or by the old Celery task, which never
    # wrote a log row) — otherwise those show "Not yet reset" forever.
    quota_last = {}
    for q in AgentTokenQuota.objects.filter(next_reset_at__isnull=False):
        quota_next[(q.company_id, q.agent_name)] = q.next_reset_at
        if q.last_reset_at:
            quota_last[(q.company_id, q.agent_name)] = q.last_reset_at
    # Most-recent actual reset per (company, agent), so the row can show when the
    # last reset happened (or "not yet" for a freshly-assigned key).
    last_reset = {}
    for r in WeeklyResetLog.objects.order_by('-reset_at').values('company_id', 'agent_name', 'reset_at'):
        key = (r['company_id'], r['agent_name'])
        if key not in last_reset:
            last_reset[key] = r['reset_at']
    upcoming = []
    for k in up_keys[:500]:
        nra = quota_next.get((k.company_id, k.agent_name))
        if not nra:
            continue
        # Prefer whichever source is NEWER, not just the log. Resets applied
        # by the old Celery task updated the quota but wrote no log row, so a
        # log-first rule would report a months-old reset as the latest one.
        _cands = [
            d for d in (
                last_reset.get((k.company_id, k.agent_name)),
                quota_last.get((k.company_id, k.agent_name)),
            ) if d
        ]
        lra = max(_cands) if _cands else None
        upcoming.append({
            'key_id': k.id,
            'company_id': k.company_id,
            'company_name': k.company.name if k.company_id else '',
            'agent_name': k.agent_name,
            'agent_label': agent_labels.get(k.agent_name, k.agent_name),
            'last_reset_at': lra.isoformat() if lra else None,
            'next_reset_at': nra.isoformat(),
            'reset_interval_days': getattr(k, 'reset_interval_days', 7),
            'tokens_per_period': k.tokens_per_period,
            'key_status': k.status,
            'is_expired': k.status == 'expired',
            'valid_until': k.valid_until.isoformat() if k.valid_until else None,
        })
    # Expired rows last: they are stalled, not genuinely upcoming.
    upcoming.sort(key=lambda x: (x['is_expired'], x['next_reset_at']))

    return Response({
        'status': 'success',
        'logs': logs,
        'upcoming': upcoming,
        'pagination': {
            'page': page,
            'page_size': page_size,
            'total': total,
            'total_pages': max((total + page_size - 1) // page_size, 1),
        },
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def key_events(request):
    """Managed-key lifecycle history (assign/renew/expire/revoke) across all companies.

    CompanyAPIKey is overwritten on each re-issue, so this log is the only
    place a previous expiry or renewal date survives.

    Query params (all optional): company_id, agent_name, limit (default 50, max 200).
    """
    qs = KeyEventLog.objects.select_related('company').all()

    company_id = request.query_params.get('company_id')
    if company_id:
        qs = qs.filter(company_id=company_id)
    agent_name = (request.query_params.get('agent_name') or '').strip()
    if agent_name:
        qs = qs.filter(agent_name=agent_name)

    try:
        limit = min(max(int(request.query_params.get('limit', 50)), 1), 200)
    except (TypeError, ValueError):
        limit = 50

    agent_labels = dict(AGENT_CHOICES)
    events = [{
        'id': e.id,
        'company_id': e.company_id,
        'company_name': e.company.name if e.company_id else '',
        'agent_name': e.agent_name,
        'agent_label': agent_labels.get(e.agent_name, e.agent_name),
        'event': e.event,
        'event_label': e.get_event_display(),
        'occurred_at': e.occurred_at.isoformat(),
        'provider': e.provider,
        'valid_until': e.valid_until.isoformat() if e.valid_until else None,
        'tokens_per_period': e.tokens_per_period,
        'renewal_period': e.renewal_period,
        'note': e.note,
    } for e in qs[:limit]]

    return Response({'status': 'success', 'events': events})


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def update_reset_schedule(request):
    """Change the token-reset schedule for one managed key.

    Body: { key_id, reset_interval_days, tokens_per_period?, recompute_next? (default True) }

    Sets the key's reset_interval_days (and tokens_per_period when given) and,
    when recompute_next is true, resets the linked quota's next_reset_at to
    (now + interval) so the change takes effect from now rather than only after
    the next scheduled reset. A new tokens_per_period is applied to the quota's
    per-reset limit immediately.
    """
    try:
        key_id = request.data.get('key_id')
        interval = int(request.data.get('reset_interval_days') or 0)
    except (TypeError, ValueError):
        return Response({'status': 'error', 'message': 'Invalid reset_interval_days'},
                        status=status.HTTP_400_BAD_REQUEST)
    if not key_id or interval < 1:
        return Response({'status': 'error', 'message': 'key_id and a positive reset_interval_days are required'},
                        status=status.HTTP_400_BAD_REQUEST)
    interval = max(1, min(interval, 365))
    recompute_next = request.data.get('recompute_next', True)

    # Optional: new tokens-per-reset amount. Absent/blank means "leave as is".
    tokens_raw = request.data.get('tokens_per_period', None)
    tokens_per_period = None
    if tokens_raw is not None and str(tokens_raw).strip() != '':
        try:
            tokens_per_period = max(0, int(tokens_raw))
        except (TypeError, ValueError):
            return Response({'status': 'error', 'message': 'Invalid tokens_per_period'},
                            status=status.HTTP_400_BAD_REQUEST)

    try:
        key = CompanyAPIKey.objects.get(pk=key_id, mode='managed')
    except CompanyAPIKey.DoesNotExist:
        return Response({'status': 'error', 'message': 'Managed key not found'},
                        status=status.HTTP_404_NOT_FOUND)

    update_fields = ['reset_interval_days']
    key.reset_interval_days = interval
    if tokens_per_period is not None:
        key.tokens_per_period = tokens_per_period
        update_fields.append('tokens_per_period')
    key.save(update_fields=update_fields)

    # Apply changes to the linked quota: next reset date and/or per-reset limit.
    quota_update = {}
    next_reset_at = None
    if recompute_next and key.renewal_period != 'none':
        next_reset_at = timezone.now() + _td(days=interval)
        quota_update['next_reset_at'] = next_reset_at
    if tokens_per_period is not None:
        quota_update['managed_included_tokens'] = tokens_per_period
    if quota_update:
        AgentTokenQuota.objects.filter(
            company_id=key.company_id, agent_name=key.agent_name,
        ).update(**quota_update)

    return Response({
        'status': 'success',
        'key_id': key.id,
        'reset_interval_days': interval,
        'tokens_per_period': key.tokens_per_period,
        'next_reset_at': next_reset_at.isoformat() if next_reset_at else None,
    })


def _serialize_plan(p):
    return {
        'id': p.id,
        'agent_name': p.agent_name,
        'label': p.display_label,
        'duration_days': p.duration_days,
        'price_usd': float(p.price_usd),
        'is_active': p.is_active,
        'sort_order': p.sort_order,
        'billing_interval': p.billing_interval,
        'stripe_price_id': p.stripe_price_id,             # test mode
        'stripe_live_price_id': p.stripe_live_price_id,   # live mode (core/stripe_mode.py)
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def list_agent_plans(request):
    """All agent subscription plans (optionally filtered by ?agent_name=)."""
    qs = AgentPlan.objects.all()
    agent_name = (request.query_params.get('agent_name') or '').strip()
    if agent_name:
        qs = qs.filter(agent_name=agent_name)
    return Response({'status': 'success', 'plans': [_serialize_plan(p) for p in qs]})


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def save_agent_plans(request):
    """Save the plans for ONE agent — at most one monthly and one yearly.

    Body: { agent_name, plans: [{ billing_interval, price_usd, label?, is_active? }] }

    An agent gets two plans at most, keyed by billing_interval. Stripe bills on the
    interval and the subscription runs until cancelled, so a duration is not a thing
    the customer buys any more; several monthly plans would be the same subscription
    at different prices. `duration_days` is therefore derived, not accepted.

    Rows are matched to existing ones BY INTERVAL and updated in place. They are
    never deleted and recreated: a plan owns a Stripe Price, so recreating the row
    drops `stripe_price_id` and the next sync mints a fresh Price, orphaning the old
    one while live subscriptions still reference it.

    Stripe Prices are immutable, so a changed amount means minting a new Price and
    archiving the old — handled by `sync_agent_plans_to_stripe` below. Existing
    subscribers stay on the Price they signed up at.
    """
    agent_name = (request.data.get('agent_name') or '').strip()
    if agent_name not in {name for name, _ in AGENT_CHOICES}:
        return Response({'status': 'error', 'message': 'Invalid agent_name.'}, status=status.HTTP_400_BAD_REQUEST)
    plans = request.data.get('plans') or []
    if not isinstance(plans, list):
        return Response({'status': 'error', 'message': 'plans must be a list.'}, status=status.HTTP_400_BAD_REQUEST)

    # Derived, not accepted: kept only so legacy one-time rows stay non-null.
    DAYS_FOR = {'month': 30, 'year': 365}

    # Reject duplicates loudly rather than silently keeping the last one — an admin
    # who sent two monthly plans meant something, and guessing which wins is worse
    # than telling them.
    seen_intervals = set()
    for p in plans:
        iv = p.get('billing_interval') or 'month'
        if iv not in ('month', 'year'):
            return Response({
                'status': 'error',
                'message': f"billing_interval must be 'month' or 'year', got '{iv}'.",
            }, status=status.HTTP_400_BAD_REQUEST)
        if iv in seen_intervals:
            return Response({
                'status': 'error',
                'message': f'Only one {iv}ly plan is allowed per agent. '
                           'To change the price, edit the existing plan.',
            }, status=status.HTTP_400_BAD_REQUEST)
        seen_intervals.add(iv)

    # Reject unusable prices up front. This used to `continue` silently, which was
    # worse than it looks: the skipped interval then fell into `removed` below and
    # its plan was destroyed, so a typo in one field deleted a live plan.
    for p in plans:
        try:
            value = float(p.get('price_usd') or 0)
        except (TypeError, ValueError):
            return Response({
                'status': 'error',
                'message': f"price_usd must be a number, got {p.get('price_usd')!r}.",
            }, status=status.HTTP_400_BAD_REQUEST)
        if value < 0:
            return Response({
                'status': 'error',
                'message': 'price_usd cannot be negative.',
            }, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        # Lock the agent's rows for the transaction. Without this, two concurrent
        # saves both read an empty/stale set and both create — which is how
        # duplicate plans (and duplicate Stripe Prices) appeared despite the
        # payload-level check above.
        existing = list(AgentPlan.objects.select_for_update().filter(agent_name=agent_name))

        # Interval is the identity of a plan now, so it is the only match key.
        # Prefer the ACTIVE row: inactive rows are history and may still own the
        # Stripe Price a live subscription bills against, so reviving one would
        # both strand that subscriber and collide with the uniqueness constraint.
        by_interval = {}
        for row in existing:
            current = by_interval.get(row.billing_interval)
            if current is None or (row.is_active and not current.is_active):
                by_interval[row.billing_interval] = row

        kept_ids = set()
        saved = []
        for i, p in enumerate(plans):
            price = float(p.get('price_usd') or 0)
            billing_interval = p.get('billing_interval') or 'month'
            days = DAYS_FOR[billing_interval]

            row = by_interval.get(billing_interval)

            sort_order = int(p.get('sort_order', i)) if str(p.get('sort_order', i)).isdigit() else i
            label = (p.get('label') or '').strip()[:80]
            is_active = bool(p.get('is_active', True))

            if row is None:
                row = AgentPlan.objects.create(
                    agent_name=agent_name,
                    duration_days=days,
                    price_usd=price,
                    label=label,
                    is_active=is_active,
                    sort_order=sort_order,
                    billing_interval=billing_interval,
                )
            else:
                row.duration_days = days
                row.price_usd = price
                row.label = label
                row.is_active = is_active
                row.sort_order = sort_order
                row.billing_interval = billing_interval
                row.save(update_fields=[
                    'duration_days', 'price_usd', 'label', 'is_active',
                    'sort_order', 'billing_interval', 'updated_at',
                ])
            kept_ids.add(row.id)
            saved.append(row)

        # Turn off what the admin dropped — never delete it. A dropped row still
        # owns the Stripe Price that any subscriber on that plan is billing
        # against; deleting it discards the only local record of that Price while
        # Stripe keeps charging it. Deactivating keeps the history and satisfies
        # the is_active-conditional uniqueness constraint just as well.
        removed = [p for p in existing if p.id not in kept_ids and p.is_active]
        if removed:
            AgentPlan.objects.filter(id__in=[p.id for p in removed]).update(is_active=False)

    # Reconcile Stripe outside the transaction — a Stripe timeout must not roll
    # back plans the admin has already been told were saved.
    sync_warning = None
    try:
        from core.stripe_sync import sync_agent_plans_to_stripe
        sync_agent_plans_to_stripe(agent_name, archive_prices_for=removed)
    except Exception as exc:
        logger.error('Stripe sync after saving %s plans failed: %s', agent_name, exc, exc_info=True)
        # This must not read as a clean save. On a price EDIT the row now holds the
        # new price_usd while stripe_price_id still points at the old Stripe Price,
        # so checkout keeps charging the old amount with nothing on screen to say
        # so. Tell the admin to re-run the sync.
        sync_warning = (
            'Plans were saved, but syncing them to Stripe failed. Prices shown here '
            'are NOT yet live — customers will be charged the previous amount until '
            '`python manage.py sync_stripe_plans --agent %s` is run.' % agent_name
        )

    saved = list(AgentPlan.objects.filter(id__in=[p.id for p in saved]))
    payload = {'status': 'success', 'plans': [_serialize_plan(p) for p in saved]}
    if sync_warning:
        payload['warning'] = sync_warning
    return Response(payload)


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def key_events(request):
    """Managed-key lifecycle history across companies (admin view).

    Query params (optional): company_id, agent_name, event, limit (max 200).
    """
    qs = KeyEventLog.objects.select_related('company', 'actor').all()

    company_id = request.query_params.get('company_id')
    if company_id:
        qs = qs.filter(company_id=company_id)
    agent_name = (request.query_params.get('agent_name') or '').strip()
    if agent_name:
        qs = qs.filter(agent_name=agent_name)
    event = (request.query_params.get('event') or '').strip()
    if event:
        qs = qs.filter(event=event)

    try:
        limit = min(max(int(request.query_params.get('limit', 100)), 1), 200)
    except (TypeError, ValueError):
        limit = 100

    agent_labels = dict(AGENT_CHOICES)
    events = [{
        'id': e.id,
        'company_id': e.company_id,
        'company_name': e.company.name if e.company_id else '',
        'agent_name': e.agent_name,
        'agent_label': agent_labels.get(e.agent_name, e.agent_name),
        'event': e.event,
        'event_label': e.get_event_display(),
        'occurred_at': e.occurred_at.isoformat(),
        'provider': e.provider,
        'valid_until': e.valid_until.isoformat() if e.valid_until else None,
        'tokens_per_period': e.tokens_per_period,
        'renewal_period': e.renewal_period,
        'actor': e.actor.username if e.actor else None,
        'note': e.note,
    } for e in qs[:limit]]

    return Response({'status': 'success', 'events': events})
