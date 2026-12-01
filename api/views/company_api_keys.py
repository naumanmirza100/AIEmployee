"""Company-user facing API for per-agent LLM keys + key requests.

Scope:
  - List the company's purchased agents with current key state + quota.
  - Let the user register / update / revoke their own BYOK key.
  - Let the user raise a KeyRequest asking admin to provision a managed key.

A user NEVER sees a plaintext key — only the masked display (`sk-12********wxyz`).
Managed keys are assigned by a superadmin via the admin API; this view is
strictly user-side.
"""
import logging

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.response import Response

from api.authentication import CompanyUserTokenAuthentication
from api.permissions import IsCompanyAdmin, IsCompanyUserOnly
from core.modules import INCLUDED_WITH, has_module
from core.models import (
    AGENT_CHOICES,
    AGENT_DEFAULT_PROVIDER,
    PROVIDER_CHOICES,
    AgentTokenQuota,
    CompanyAPIKey,
    CompanyModulePurchase,
    KeyRequest,
    WeeklyResetLog,
    KeyEventLog,
    AgentPlan,
)


logger = logging.getLogger(__name__)

# Resolved live from the Agent table — see core.api_key_service._ValidAgents.
from core.api_key_service import (  # noqa: E402
    VALID_AGENTS, provider_supported, supported_providers, unsupported_provider_message,
)

VALID_PROVIDERS = {name for name, _ in PROVIDER_CHOICES}

_PROVIDER_VALIDATE = {
    'openai':  ('https://api.openai.com/v1/models',                         lambda k: {'Authorization': f'Bearer {k}'}),
    'groq':    ('https://api.groq.com/openai/v1/models',                    lambda k: {'Authorization': f'Bearer {k}'}),
    'claude':  ('https://api.anthropic.com/v1/models',                      lambda k: {'x-api-key': k, 'anthropic-version': '2023-06-01'}),
    'grok':    ('https://api.x.ai/v1/models',                               lambda k: {'Authorization': f'Bearer {k}'}),
    'gemini':  ('https://generativelanguage.googleapis.com/v1beta/models',   lambda k: {'x-goog-api-key': k}),
}


def _admins_only(request):
    """The refusal for a dashboard login that is not an owner or admin, else None.

    Every login of the company could add, replace or delete its AI keys,
    switch an agent's AI off for everyone (the public support chat included),
    change the spending cap and raise paid key requests. Looking stays open to
    all; changing is for the people who run the account. Roles are given on
    the Logins and roles page (api/views/company_logins.py).
    """
    if getattr(request.user, 'role', None) in IsCompanyAdmin.ADMIN_ROLES:
        return None
    return Response({'status': 'error', 'code': 'admins_only',
                     'message': 'Only an owner or admin of your company can change AI keys.'},
                    status=status.HTTP_403_FORBIDDEN)


def _validate_byok_key(provider: str, api_key: str):
    """Make a cheap GET (list models) to confirm the key is accepted by the provider.
    Returns (is_valid: bool, user_facing_error: str).
    On unexpected network errors we allow the save so a timeout never blocks a real key.
    """
    entry = _PROVIDER_VALIDATE.get(provider)
    if not entry:
        return True, ''
    url, make_headers = entry
    try:
        import httpx
        with httpx.Client(timeout=8) as client:
            resp = client.get(url, headers=make_headers(api_key))
        if resp.status_code == 401:
            return False, 'Invalid API key — the provider rejected it. Please check you copied the key correctly.'
        if resp.status_code == 403:
            return False, 'API key rejected — it does not have the required permissions. Check your key scopes.'
        if resp.status_code >= 400:
            return False, 'The provider rejected this key. Please verify the key is correct and active.'
        return True, ''
    except httpx.TimeoutException:
        logger.warning('BYOK key validation timed out for provider %s', provider)
        return True, ''   # timeout → allow save, don't block legitimate keys
    except Exception as exc:
        logger.warning('BYOK key validation unexpected error for %s: %s', provider, exc)
        return True, ''   # network issue → allow save


def _serialize_key(key: CompanyAPIKey):
    return {
        'id': key.id,
        'mode': key.mode,
        'provider': key.provider,
        'masked': key.masked_display,
        'status': key.status,
        'assigned_by': key.assigned_by.username if key.assigned_by else None,
        'renewal_period': key.renewal_period,
        'valid_until': key.valid_until.isoformat() if key.valid_until else None,
        'tokens_per_period': key.tokens_per_period,
        'updated_at': key.updated_at.isoformat(),
    }


def _serialize_quota(quota: AgentTokenQuota, agent_name: str = None):
    if not quota:
        return None
    provider_breakdown = {
        row.provider: row.used_tokens
        for row in quota.provider_usage.all()
    }
    default_provider = AGENT_DEFAULT_PROVIDER.get(agent_name or quota.agent_name, 'openai')
    if not provider_breakdown and quota.used_tokens > 0:
        provider_breakdown = {default_provider: quota.used_tokens}
    else:
        # Attribute any untracked tokens (usage before per-provider logging existed)
        # to the default provider so the breakdown sum matches the total.
        untracked = quota.used_tokens - sum(provider_breakdown.values())
        if untracked > 0:
            provider_breakdown[default_provider] = provider_breakdown.get(default_provider, 0) + untracked
    return {
        'included_tokens': quota.included_tokens,
        'used_tokens': quota.used_tokens,
        'remaining': quota.remaining,
        'is_exhausted': quota.is_exhausted,
        'byok_tokens_info': quota.byok_tokens_info,
        'managed_included_tokens': quota.managed_included_tokens,
        'managed_used_tokens': quota.managed_used_tokens,
        'managed_is_exhausted': quota.managed_included_tokens > 0 and quota.managed_used_tokens >= quota.managed_included_tokens,
        'preferred_pool': quota.preferred_pool,
        'byok_token_limit': quota.byok_token_limit,
        'provider_breakdown': provider_breakdown,
        'default_provider': default_provider,
        'next_reset_at': quota.next_reset_at.isoformat() if quota.next_reset_at else None,
        'last_reset_at': quota.last_reset_at.isoformat() if quota.last_reset_at else None,
    }


def _ai_calls_by_agent(company, days=30):
    """{agent: {calls, failed, tokens}} over the last `days`, from LLMUsage —
    one row per AI call, written by the shared BaseAgent."""
    from datetime import timedelta
    from django.db.models import Count, Q, Sum
    from django.utils import timezone
    from Frontline_agent.models import LLMUsage
    rows = (LLMUsage.objects
            .filter(company=company, created_at__gte=timezone.now() - timedelta(days=days))
            .exclude(agent='')
            .values('agent')
            .annotate(calls=Count('id'), failed=Count('id', filter=Q(success=False)),
                      tokens=Sum('total_tokens')))
    return {r['agent']: {'calls': r['calls'], 'failed': r['failed'], 'tokens': r['tokens'] or 0} for r in rows}


def _has_agent(company, agent_name) -> bool:
    """Bought, or included (`core.modules.INCLUDED_WITH`)."""
    if agent_name in INCLUDED_WITH:
        return has_module(company, agent_name)
    return CompanyModulePurchase.objects.filter(company=company, module_name=agent_name, status='active').exists()


@api_view(['GET'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def list_agent_keys(request):
    """Return one row per purchased agent with its key + quota state.

    Frontend uses this to render the "API Keys" settings tab. Agents the
    company has NOT purchased are omitted — they can't configure a key until
    they buy the agent.
    """
    company = request.user.company

    purchases = (
        CompanyModulePurchase.objects
        .filter(company=company, status='active')
        .values_list('module_name', flat=True)
    )
    purchased = set(purchases)
    # Agents that come included (the Company Assistant, with two agents or more) have tokens like any other.
    purchased |= {name for name in INCLUDED_WITH if has_module(company, name)}

    keys_by_agent = {}
    # Active keys first — these always win
    for k in CompanyAPIKey.objects.filter(company=company, status='active'):
        keys_by_agent.setdefault(k.agent_name, {})[k.mode] = k
    # Show expired managed key when no active managed key exists (so Renew button appears)
    for k in CompanyAPIKey.objects.filter(company=company, mode='managed', status='expired').order_by('-updated_at'):
        if 'managed' not in keys_by_agent.get(k.agent_name, {}):
            keys_by_agent.setdefault(k.agent_name, {})['managed'] = k
    # Show the most-recently revoked managed key only when no active/expired managed key exists
    for k in CompanyAPIKey.objects.filter(company=company, mode='managed', status='revoked').order_by('-updated_at'):
        if 'managed' not in keys_by_agent.get(k.agent_name, {}):
            keys_by_agent.setdefault(k.agent_name, {})['managed'] = k

    quotas_by_agent = {
        q.agent_name: q
        for q in AgentTokenQuota.objects.filter(company=company).prefetch_related('provider_usage')
    }

    usage_by_agent = _ai_calls_by_agent(company)
    from core.ai_spend import company_month
    spend_by_agent = company_month(company)

    rows = []
    for agent_name, agent_label in AGENT_CHOICES:
        if agent_name not in purchased:
            continue
        agent_keys = keys_by_agent.get(agent_name, {})
        rows.append({
            'agent_name': agent_name,
            'agent_label': agent_label,
            'byok': _serialize_key(agent_keys['byok']) if 'byok' in agent_keys else None,
            'managed': _serialize_key(agent_keys['managed']) if 'managed' in agent_keys else None,
            'quota': _serialize_quota(quotas_by_agent.get(agent_name), agent_name),
            'default_provider': AGENT_DEFAULT_PROVIDER.get(agent_name, 'openai'),
            # null = any provider; otherwise the only ones the key form offers.
            'supported_providers': list(supported_providers(agent_name) or []) or None,
            # AI calls in the last 30 days, from the per-call log.
            # None when the agent logs no calls: Marketing, Operations, AI SDR and Reply Draft count tokens
            # but write no per-call rows, so the page said "0 AI calls" beside 30K tokens used.
            'usage_30d': usage_by_agent.get(agent_name),
            # This month in dollars (22 Nov 2026, core/ai_spend.py): what the platform's tokens cost, and what
            # the company's own key cost them with their provider.
            'spend_month': spend_by_agent.get(agent_name),
        })

    return Response({
        'status': 'success',
        'providers': [{'value': v, 'label': l} for v, l in PROVIDER_CHOICES],
        'agents': rows,
        # Whether this login may change anything here, so the page can say so.
        'can_manage': getattr(request.user, 'role', None) in IsCompanyAdmin.ADMIN_ROLES,
    })


@api_view(['POST'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def upsert_byok_key(request):
    """Create or replace the company's BYOK key for one agent.

    Body: { agent_name, provider, api_key }
    Requires the company to have an active purchase for the agent.
    """
    refused = _admins_only(request)
    if refused:
        return refused
    company = request.user.company
    agent_name = (request.data.get('agent_name') or '').strip()
    provider = (request.data.get('provider') or 'openai').strip()
    api_key = (request.data.get('api_key') or '').strip()

    if agent_name not in VALID_AGENTS:
        return Response({'status': 'error', 'message': 'Invalid agent_name'},
                        status=status.HTTP_400_BAD_REQUEST)
    if provider not in VALID_PROVIDERS:
        return Response({'status': 'error', 'message': 'Invalid provider'},
                        status=status.HTTP_400_BAD_REQUEST)
    if not provider_supported(agent_name, provider):
        return Response({'status': 'error', 'code': 'unsupported_provider',
                         'message': unsupported_provider_message(agent_name, provider)},
                        status=status.HTTP_400_BAD_REQUEST)
    if len(api_key) < 10:
        return Response({'status': 'error', 'message': 'API key looks too short to be valid'},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        api_key.encode('latin-1')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return Response({'status': 'error', 'message': 'API key contains invalid characters. Please paste only the plain key text.'},
                        status=status.HTTP_400_BAD_REQUEST)

    has_purchase = _has_agent(company, agent_name)
    if not has_purchase:
        return Response(
            {'status': 'error', 'message': 'You must purchase this agent before adding a BYOK key.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    # Validate the key against the provider before storing it
    is_valid, err_msg = _validate_byok_key(provider, api_key)
    if not is_valid:
        return Response({'status': 'error', 'message': err_msg}, status=status.HTTP_400_BAD_REQUEST)

    key, created = CompanyAPIKey.objects.get_or_create(
        company=company, agent_name=agent_name, mode='byok',
        defaults={'provider': provider, 'encrypted_key': ''},
    )
    key.provider = provider
    key.status = 'active'
    key.set_plaintext_key(api_key)
    key.save()

    # Reset BYOK usage counter, token cap, and notification flags — new key = fresh start
    AgentTokenQuota.objects.filter(company=company, agent_name=agent_name).update(
        byok_tokens_info=0,
        byok_token_limit=0,
        byok_notified_80pct=False,
        byok_notified_90pct=False,
        byok_notified_100pct=False,
    )
    # Use the key that was just saved. Every agent starts on the 'managed'
    # preference, which made resolve_for_call skip the company's own key: the
    # agent went on spending free tokens while the page said "BYOK Active".
    # An agent the company switched off ('none') stays off.
    AgentTokenQuota.objects.filter(company=company, agent_name=agent_name).exclude(
        preferred_pool='none').update(preferred_pool='byok')

    # In-app notification to the user who added/updated the key
    try:
        from project_manager_agent.models import PMNotification
        agent_label = dict(AGENT_CHOICES).get(agent_name, agent_name)
        action = 'added' if created else 'updated'
        PMNotification.objects.create(
            company_user=request.user,
            notification_type='custom',
            severity='info',
            title=f'API key {action} — {agent_label}',
            message=(
                f'Your {provider.upper()} API key for {agent_label} has been {action} successfully. '
                f'Calls for this agent will now use your own key.'
            ),
        )
    except Exception:
        pass

    return Response({'status': 'success', 'key': _serialize_key(key), 'created': created})


@api_view(['DELETE'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def revoke_byok_key(request, agent_name):
    """Delete the company's BYOK key for one agent.

    Managed keys can NOT be revoked via this endpoint — only by a superadmin.
    """
    refused = _admins_only(request)
    if refused:
        return refused
    company = request.user.company
    deleted, _ = CompanyAPIKey.objects.filter(
        company=company, agent_name=agent_name, mode='byok',
    ).delete()
    # With no key of its own left, the agent goes back to the default order:
    # a managed key if there is one, else free tokens.
    AgentTokenQuota.objects.filter(company=company, agent_name=agent_name, preferred_pool='byok').update(
        preferred_pool='managed')
    return Response({'status': 'success', 'deleted': deleted})


@api_view(['POST'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def set_token_pool(request):
    """Set the preferred token pool for an agent.

    Body: { agent_name, preferred_pool }
    preferred_pool: 'free' | 'managed' | 'byok' | 'none'
    'none' disables all LLM calls for this agent until changed.
    """
    refused = _admins_only(request)
    if refused:
        return refused
    company = request.user.company
    agent_name = (request.data.get('agent_name') or '').strip()
    preferred_pool = (request.data.get('preferred_pool') or '').strip()

    if agent_name not in {name for name, _ in AGENT_CHOICES}:
        return Response({'status': 'error', 'message': 'Invalid agent_name'},
                        status=status.HTTP_400_BAD_REQUEST)
    if preferred_pool not in ('free', 'managed', 'byok', 'none'):
        return Response({'status': 'error', 'message': "preferred_pool must be 'free', 'managed', 'byok', or 'none'"},
                        status=status.HTTP_400_BAD_REQUEST)

    quota, _ = AgentTokenQuota.objects.get_or_create(
        company=company, agent_name=agent_name,
        defaults={'included_tokens': 0},
    )
    quota.preferred_pool = preferred_pool
    quota.save(update_fields=['preferred_pool'])
    return Response({'status': 'success', 'preferred_pool': preferred_pool})


@api_view(['POST'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def set_byok_limit(request):
    """Set or clear the user's self-imposed BYOK spending cap.

    Body: { agent_name, limit }  — limit: integer tokens, 0 = no limit (clear).
    The cap is real: once the key has used this many tokens the agent stops
    (`ByokCapReached` in resolve_for_call) until the cap is raised or removed.
    The page and the alerts used to call it a soft cap that never blocks.
    """
    refused = _admins_only(request)
    if refused:
        return refused
    company = request.user.company
    agent_name = (request.data.get('agent_name') or '').strip()
    try:
        limit = max(0, int(request.data.get('limit', 0)))
    except (TypeError, ValueError):
        return Response({'status': 'error', 'message': 'limit must be an integer'},
                        status=status.HTTP_400_BAD_REQUEST)

    if agent_name not in {name for name, _ in AGENT_CHOICES}:
        return Response({'status': 'error', 'message': 'Invalid agent_name'},
                        status=status.HTTP_400_BAD_REQUEST)

    quota, _ = AgentTokenQuota.objects.get_or_create(
        company=company, agent_name=agent_name,
        defaults={'included_tokens': 0},
    )
    quota.byok_token_limit = limit
    quota.save(update_fields=['byok_token_limit'])
    return Response({'status': 'success', 'byok_token_limit': limit})


@api_view(['GET'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def list_key_requests(request):
    """List this company's KeyRequests — only for agents with active purchases."""
    from django.db.models import OuterRef, Exists
    company = request.user.company
    active_purchase_sq = CompanyModulePurchase.objects.filter(
        company=company,
        module_name=OuterRef('agent_name'),
        status='active',
    )
    reqs = (
        KeyRequest.objects
        .filter(company=company)
        .annotate(has_active_purchase=Exists(active_purchase_sq))
        .filter(has_active_purchase=True)
        .select_related('requested_by', 'resolved_by')
        .order_by('-created_at')
    )

    # Bulk-fetch linked key statuses to avoid N+1
    linked_key_ids = [r.linked_key_id for r in reqs if r.linked_key_id]
    linked_key_statuses = {}
    if linked_key_ids:
        for pk, st, vu in CompanyAPIKey.objects.filter(pk__in=linked_key_ids).values_list('pk', 'status', 'valid_until'):
            linked_key_statuses[pk] = {'status': st, 'valid_until': vu.isoformat() if vu else None}

    data = []
    for r in reqs:
        # was_assigned: record was once key_assigned/approved then revoked.
        # Frontend splits it into two timeline nodes (Assigned → Revoked).
        was_assigned = r.status == 'revoked' and r.resolved_at is not None
        data.append({
            'id': r.id,
            'agent_name': r.agent_name,
            'agent_label': r.get_agent_name_display(),
            'provider': r.provider,
            'note': r.note,
            'preferred_duration': r.preferred_duration,
            'is_renewal': r.is_renewal,
            'status': r.status,
            'was_assigned': was_assigned,
            'revoked_at': r.updated_at.isoformat() if was_assigned else None,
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
            # linked_key_id lets the timeline collapse repeated "Key Expired"
            # nodes: several requests can reference the SAME key, and without
            # the id the UI cannot tell one key's single expiry from many.
            'linked_key_id': r.linked_key_id,
            'linked_key_status': linked_key_statuses.get(r.linked_key_id, {}).get('status'),
            'linked_key_valid_until': linked_key_statuses.get(r.linked_key_id, {}).get('valid_until'),
        })
    return Response({'status': 'success', 'requests': data})


@api_view(['POST'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def create_key_request(request):
    """Raise a KeyRequest: user asks admin to assign a managed key.

    Body: { agent_name, provider?, note?, preferred_duration?, is_renewal? }
    Only one pending request per (company, agent) — if one exists, we return it.
    is_renewal=true: request is for renewing an expired key (same flow, tagged differently).
    """
    refused = _admins_only(request)
    if refused:
        return refused
    try:
        company = getattr(request.user, 'company', None)
        if company is None:
            return Response(
                {'status': 'error', 'message': 'No company linked to this user.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        agent_name = (request.data.get('agent_name') or '').strip()
        provider = (request.data.get('provider') or 'openai').strip()
        note = (request.data.get('note') or '').strip()
        preferred_duration = (request.data.get('preferred_duration') or 'monthly').strip()
        if preferred_duration not in ('monthly', 'yearly'):
            preferred_duration = 'monthly'
        is_renewal = bool(request.data.get('is_renewal', False))

        if agent_name not in VALID_AGENTS:
            return Response({'status': 'error', 'message': 'Invalid agent_name'},
                            status=status.HTTP_400_BAD_REQUEST)
        if provider not in VALID_PROVIDERS:
            return Response({'status': 'error', 'message': 'Invalid provider'},
                            status=status.HTTP_400_BAD_REQUEST)
        if not provider_supported(agent_name, provider):
            return Response({'status': 'error', 'code': 'unsupported_provider',
                             'message': unsupported_provider_message(agent_name, provider)},
                            status=status.HTTP_400_BAD_REQUEST)

        has_purchase = _has_agent(company, agent_name)
        if not has_purchase:
            return Response(
                {'status': 'error', 'message': 'Purchase this agent before requesting a key.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        existing = KeyRequest.objects.filter(
            company=company, agent_name=agent_name, status='pending'
        ).first()
        if existing:
            return Response({
                'status': 'success',
                'already_pending': True,
                'request_id': existing.id,
            })

        req = KeyRequest.objects.create(
            company=company,
            requested_by=request.user,
            agent_name=agent_name,
            provider=provider,
            note=note,
            preferred_duration=preferred_duration,
            is_renewal=is_renewal,
        )

        # Broadcast to admins so they see it without polling the dashboard.
        # Notification failures must NEVER fail the underlying request — the
        # KeyRequest row is already persisted at this point and the admin can
        # still see it in the dashboard list.
        try:
            from core.notification_utils import notify_admins
            action = "renewal" if is_renewal else "request"
            notify_admins(
                title=f"New managed-key {action} — {company.name}",
                message=(
                    f"{company.name} is requesting a "
                    f"{'renewal of' if is_renewal else 'managed'} "
                    f"{provider.upper()} key for {req.get_agent_name_display()}."
                ),
                action_url='/admin/api-keys',
                notification_type='key_request_new',
            )
        except Exception as notify_exc:
            logger.warning(
                "create_key_request: notify_admins failed for KeyRequest=%s: %s",
                req.id, notify_exc, exc_info=True,
            )

        return Response({
            'status': 'success',
            'request_id': req.id,
            'is_renewal': is_renewal,
        })

    except Exception as exc:
        logger.error(
            "create_key_request failed (user=%s, payload=%s): %s",
            getattr(request.user, 'id', None), request.data, exc,
            exc_info=True,
        )
        return Response(
            {
                'status': 'error',
                'message': 'Could not create the key request. Please try again.',
                'detail': str(exc),
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(['POST'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def create_key_checkout_session(request, request_id):
    """Create a Stripe Checkout Session for a payment_pending key request."""
    refused = _admins_only(request)
    if refused:
        return refused
    import stripe
    from django.conf import settings
    company = request.user.company
    try:
        req = KeyRequest.objects.select_related('company').get(pk=request_id, company=company)
    except KeyRequest.DoesNotExist:
        return Response({'status': 'error', 'message': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

    if req.status != 'payment_pending':
        return Response({'status': 'error', 'message': f'Request is {req.status}, expected payment_pending'},
                        status=status.HTTP_400_BAD_REQUEST)

    # The company's own Stripe mode (core/stripe_mode.py): test for the demo companies, live for everyone else.
    from core import stripe_mode
    key = stripe_mode.key_for(company)
    if not key:
        return Response({'status': 'error', 'message': 'Stripe is not configured.'},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)

    total = float((req.key_cost_snapshot or 0) + (req.service_charge_snapshot or 0))
    if total <= 0:
        return Response({'status': 'error', 'message': 'No charge due for this request.'},
                        status=status.HTTP_400_BAD_REQUEST)

    frontend_url = (getattr(settings, 'FRONTEND_URL', None) or '').rstrip('/')
    agent_label = req.get_agent_name_display()

    try:
        session = stripe.checkout.Session.create(
            mode='payment',
            payment_method_types=['card'],
            line_items=[
                {
                    'price_data': {
                        'currency': 'usd',
                        'unit_amount': int(round(float(req.key_cost_snapshot or 0) * 100)),
                        'product_data': {'name': f'{agent_label} — Managed API Key'},
                    },
                    'quantity': 1,
                },
                {
                    'price_data': {
                        'currency': 'usd',
                        'unit_amount': int(round(float(req.service_charge_snapshot or 0) * 100)),
                        'product_data': {'name': f'{agent_label} — Service Charge'},
                    },
                    'quantity': 1,
                },
            ],
            metadata={
                'type': 'key_request',
                'request_id': str(req.id),
                'company_id': str(company.id),
                'company_user_id': str(request.user.id),
            },
            success_url=f'{frontend_url}/company/settings/api-keys?key_session={{CHECKOUT_SESSION_ID}}',
            cancel_url=f'{frontend_url}/company/settings/api-keys',
            api_key=key,
        )
        req.stripe_session_id = session.id
        req.save(update_fields=['stripe_session_id'])
        return Response({'status': 'success', 'url': session.url, 'session_id': session.id})
    except stripe.error.StripeError as exc:
        logger.error('Stripe error for key request %s: %s', request_id, exc)
        return Response({'status': 'error', 'message': getattr(exc, 'user_message', None) or 'Payment setup failed.'},
                        status=status.HTTP_502_BAD_GATEWAY)


@api_view(['GET'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def verify_key_session(request, session_id):
    """Verify a Stripe session for a key request and mark payment_received."""
    import stripe
    from django.conf import settings
    from django.utils import timezone
    company = request.user.company

    # Read the session with the key of the company's own mode: a session from the other mode is not found, so a test
    # card can never pay a live company's request.
    from core import stripe_mode
    key = stripe_mode.key_for(company)
    if not key:
        return Response({'status': 'error', 'message': 'Stripe not configured.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if stripe_mode.mode_of_session_id(session_id) != stripe_mode.mode_for(company):
        return Response({'status': 'error', 'message': 'Request not found.'}, status=status.HTTP_404_NOT_FOUND)

    try:
        session = stripe.checkout.Session.retrieve(session_id, api_key=key)
    except stripe.error.StripeError as exc:
        return Response({'status': 'error', 'message': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

    if session.payment_status != 'paid':
        return Response({'status': 'pending', 'payment_status': session.payment_status})

    req = KeyRequest.objects.filter(stripe_session_id=session_id, company=company).first()
    if not req:
        return Response({'status': 'error', 'message': 'Request not found.'}, status=status.HTTP_404_NOT_FOUND)

    if req.status == 'payment_received':
        return Response({'status': 'success', 'already_confirmed': True, 'agent_label': req.get_agent_name_display()})

    if req.status != 'payment_pending':
        return Response({'status': 'error', 'message': f'Request is {req.status}.'}, status=status.HTTP_400_BAD_REQUEST)

    total = float((req.key_cost_snapshot or 0) + (req.service_charge_snapshot or 0))
    req.status = 'payment_received'
    req.amount_paid = total
    req.paid_at = timezone.now()
    req.save()

    from core.notification_utils import notify_admins
    notify_admins(
        title=f"Payment received — {req.company.name} / {req.get_agent_name_display()}",
        message=(
            f"{req.company.name} paid ${total:.2f} for a managed {req.provider.upper()} key "
            f"for {req.get_agent_name_display()} via Stripe. Please assign the key."
        ),
        action_url='/admin/api-keys',
        notification_type='key_request_new',
    )
    return Response({'status': 'success', 'agent_label': req.get_agent_name_display(), 'amount_paid': total})


@api_view(['POST'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def pay_for_key_request(request, request_id):
    """Refused. This address used to mark a key request as paid, and tell the
    platform admins "payment received, please assign the key", on the
    company's say-so: nothing checked that any money had arrived.

    A request is marked paid in one place only, `verify_key_session`, after
    Stripe confirms the checkout. A company that paid some other way tells the
    platform team, who can assign the key to a request still awaiting payment.
    """
    if not KeyRequest.objects.filter(pk=request_id, company=request.user.company).exists():
        return Response({'status': 'error', 'message': 'Not found'}, status=status.HTTP_404_NOT_FOUND)
    return Response({
        'status': 'error', 'code': 'use_checkout',
        'message': ('Pay for this request with the Pay button. If you have paid another way, '
                    'contact support and we will confirm it and assign the key.'),
    }, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def company_reset_logs(request):
    """This company's weekly managed-token reset history (own data only).

    Query params (optional): agent_name, page, page_size (default 1 / 25).
    """
    from django.db.models import OuterRef, Exists
    company = request.user.company

    # Only show history for agents the company still owns. An EXPIRED/cancelled
    # agent purchase means the company no longer has that agent at all, so its
    # reset history must not linger here. (This is distinct from an expired
    # KEY — the agent is still owned then, only the key needs renewing, and
    # that history is deliberately kept.)
    active_purchase_sq = CompanyModulePurchase.objects.filter(
        company=company,
        module_name=OuterRef('agent_name'),
        status='active',
    )
    qs = (
        WeeklyResetLog.objects
        .filter(company=company)
        .annotate(has_active_purchase=Exists(active_purchase_sq))
        .filter(has_active_purchase=True)
    )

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
    # Live next-reset per agent. The value stored on a log row is a snapshot of
    # what was scheduled at that moment, so it goes stale as soon as the
    # interval changes or the key is re-assigned. The UI shows the CURRENT
    # schedule instead, and keeps the snapshot only as a tooltip.
    live_next = {
        q.agent_name: q.next_reset_at
        for q in AgentTokenQuota.objects.filter(company=company, next_reset_at__isnull=False)
    }
    logs = [{
        'id': r.id,
        'agent_name': r.agent_name,
        'agent_label': agent_labels.get(r.agent_name, r.agent_name),
        'reset_at': r.reset_at.isoformat() if r.reset_at else None,
        'tokens_used_before_reset': r.tokens_used_before_reset,
        'new_included_limit': r.new_included_limit,
        # What the schedule says right now (None once the cycle has stopped).
        'next_reset_at': live_next[r.agent_name].isoformat() if live_next.get(r.agent_name) else None,
        # What was scheduled at the time of this reset, for reference.
        'next_reset_at_then': r.next_reset_at.isoformat() if r.next_reset_at else None,
    } for r in rows]

    # Upcoming resets — this company's active managed keys with a recurring
    # reset scheduled. Shows "next reset: <date>" even before any reset yet.
    # Expired keys are included too (their reset never fires) so the company can
    # see WHY the schedule stalled instead of the row silently disappearing.
    # Same ownership rule as the history above: agents whose purchase has
    # lapsed drop out entirely, expired KEYS stay (badged) so the company can
    # see why their schedule stalled.
    up_keys = (
        CompanyAPIKey.objects
        .filter(company=company, mode='managed', status__in=('active', 'expired'))
        .exclude(renewal_period='none')
        .annotate(has_active_purchase=Exists(active_purchase_sq))
        .filter(has_active_purchase=True)
    )
    if agent_name:
        up_keys = up_keys.filter(agent_name=agent_name)
    quota_next = {}
    # Fallback "last reset" off the quota row, for resets applied before
    # WeeklyResetLog existed (or by the old Celery task, which wrote no log
    # row) — mirrors the admin view so both screens agree.
    quota_last = {}
    for q in AgentTokenQuota.objects.filter(company=company, next_reset_at__isnull=False):
        quota_next[q.agent_name] = q.next_reset_at
        if q.last_reset_at:
            quota_last[q.agent_name] = q.last_reset_at
    # Most-recent actual reset per agent (from the logged history), so the row
    # can show "Last reset" or "Not yet reset" — mirrors the admin view.
    # (WeeklyResetLog is already imported at module level — a local import here
    # would shadow it and make the earlier `qs = WeeklyResetLog...` an
    # UnboundLocalError.)
    last_reset = {}
    for r in WeeklyResetLog.objects.filter(company=company).order_by('-reset_at').values('agent_name', 'reset_at'):
        if r['agent_name'] not in last_reset:
            last_reset[r['agent_name']] = r['reset_at']
    upcoming = []
    for k in up_keys[:100]:
        nra = quota_next.get(k.agent_name)
        if not nra:
            continue
        # Prefer whichever source is NEWER (see admin view for rationale).
        _cands = [d for d in (last_reset.get(k.agent_name), quota_last.get(k.agent_name)) if d]
        lra = max(_cands) if _cands else None
        upcoming.append({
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
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def agent_plans(request):
    """Active subscription plans an admin defined for an agent — shown to the
    company in the buy / key-request flow. Query: ?agent_name=<name>."""
    agent_name = (request.query_params.get('agent_name') or '').strip()
    qs = AgentPlan.objects.filter(is_active=True)
    if agent_name:
        qs = qs.filter(agent_name=agent_name)
    plans = [{
        'id': p.id,
        'agent_name': p.agent_name,
        'label': p.display_label,
        'duration_days': p.duration_days,
        'price_usd': float(p.price_usd),
    } for p in qs]
    return Response({'status': 'success', 'plans': plans})


@api_view(['GET'])
@authentication_classes([CompanyUserTokenAuthentication])
@permission_classes([IsCompanyUserOnly])
def company_key_events(request):
    """This company's managed-key lifecycle history (assign/renew/expire/revoke).

    CompanyAPIKey is overwritten on each re-issue, so this log is the only
    place a previous expiry or renewal date survives.

    Query params (optional): agent_name, limit (default 50, max 200).
    """
    from django.db.models import OuterRef, Exists
    company = request.user.company

    # Same ownership rule as the reset logs: an agent whose purchase has lapsed
    # is no longer the company's, so its history drops out.
    active_purchase_sq = CompanyModulePurchase.objects.filter(
        company=company,
        module_name=OuterRef('agent_name'),
        status='active',
    )
    qs = (
        KeyEventLog.objects
        .filter(company=company)
        .annotate(has_active_purchase=Exists(active_purchase_sq))
        .filter(has_active_purchase=True)
    )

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
