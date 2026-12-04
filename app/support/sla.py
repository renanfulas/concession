"""Semaforo de SLA do console de suporte: uma unica fonte de verdade.

Todo o calculo acontece aqui, em Python puro, sobre o relogio do banco
(``db_now`` vem na mesma query que ``opened_at``, entao nao existe drift).
O SQL apenas filtra e limita; ordenacao "attention" e filtro por cor operam
sobre o conjunto ja calculado, o que garante consistencia com a cor exibida.

Fase A: casos pausados (aguardando cliente ou consentimento) nunca ficam
vermelhos e o ratio exibido e o tempo total (aproximacao declarada). Na Fase B
``waiting_seconds`` passa a vir dos eventos e o relogio pausa de verdade.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping


PRIORITY_WEIGHT = {"urgent": 4, "high": 3, "normal": 2, "low": 1}
PRIORITY_LABEL_PT_BR = {
    "urgent": "urgente",
    "high": "alta",
    "normal": "normal",
    "low": "baixa",
}
PAUSED_STATUSES = {"waiting_customer", "pending_consent"}
PAUSED_EXPLANATION = {
    "waiting_customer": "aguardando cliente",
    "pending_consent": "aguardando consentimento",
}

GREEN_BELOW = 0.6

SLA_COLORS = ("green", "yellow", "red")
COLOR_FILTERS = SLA_COLORS + ("paused",)

# Codes accepted when a case is closed after its deadline (migration 020).
# Closed list, no free text: the monthly report never carries personal data.
LATE_REASONS = (
    "aguardando_peca",
    "acesso_ao_local",
    "dependencia_externa",
    "volume_acima_da_capacidade",
    "classificacao_revista",
    "outro",
)
LATE_REASON_LABEL_PT_BR = {
    "aguardando_peca": "aguardando peça ou fornecedor",
    "acesso_ao_local": "sem acesso ao local",
    "dependencia_externa": "dependência externa (prefeitura, energia, terceiro)",
    "volume_acima_da_capacidade": "volume acima da capacidade",
    "classificacao_revista": "classificação revista depois da abertura",
    "outro": "outro",
}


@dataclass(frozen=True)
class SlaAssessment:
    deadline_at: datetime
    elapsed_ratio: float
    color: str
    paused: bool
    explanation: str
    basis: str = ""


@dataclass(frozen=True)
class DomainSla:
    """Per-domain SLA override resolved from ``domain.yaml`` (``sla:`` block)."""

    minutes_by_priority: Mapping[str, int]
    basis: str = ""
    basis_by_priority: Mapping[str, str] = field(default_factory=dict)

    def basis_for(self, priority: str) -> str:
        """The basis of one priority's deadline; the domain basis otherwise."""

        return (self.basis_by_priority.get(priority) or self.basis).strip()


def domain_sla_overrides(domains: Iterable[Any]) -> dict[str, DomainSla]:
    """Map domain name -> SLA override, for domains that declare one.

    Accepts loaded ``DomainConfig`` objects so this module stays free of YAML
    and filesystem concerns. Domains without an ``sla`` block are omitted and
    keep the global ``SUPPORT_SLA_MINUTES_*`` values.
    """

    overrides: dict[str, DomainSla] = {}
    for domain in domains:
        sla = getattr(domain, "sla", None)
        if sla is None:
            continue
        minutes = sla.minutes_by_priority()
        by_priority = dict(getattr(sla, "basis_by_priority", None) or {})
        if minutes or sla.basis or by_priority:
            overrides[domain.name] = DomainSla(
                minutes_by_priority=minutes, basis=sla.basis, basis_by_priority=by_priority
            )
    return overrides


def resolve_case_sla_policy(
    priority: str, settings: Any, domain_sla: DomainSla | None = None
) -> tuple[int, str]:
    """Minutes and basis frozen into a new case when it opens (migration 020)."""

    basis = domain_sla.basis_for(priority) if domain_sla is not None else ""
    return _sla_minutes(priority, settings, domain_sla), basis


def frozen_case_sla(
    priority: str,
    sla_minutes: int | None,
    sla_basis: str | None,
    current: DomainSla | None,
) -> DomainSla | None:
    """SLA policy to assess one case with ``compute_sla``.

    The policy stored at opening wins, so editing ``domain.yaml`` later never
    rewrites the deadline of a case that is already open. Cases opened before
    migration 020 have no stored policy and keep the current domain SLA.
    """

    if sla_minutes is None:
        return current
    return DomainSla(minutes_by_priority={priority: int(sla_minutes)}, basis=sla_basis or "")


def compute_sla(
    priority: str,
    opened_at: datetime,
    status: str,
    db_now: datetime,
    settings: Any,
    waiting_seconds: float = 0,
    domain_sla: DomainSla | None = None,
) -> SlaAssessment:
    """Assess a single case against its priority SLA.

    ``opened_at`` and ``db_now`` must come from the same clock (the database's,
    fetched in the same query). ``waiting_seconds`` is Fase B: total time spent
    paused, subtracted from the active elapsed time and pushed onto the
    deadline. ``domain_sla`` overrides the global minutes for the priorities the
    case's domain declares (contract or legal deadlines).
    """

    sla_minutes = _sla_minutes(priority, settings, domain_sla)
    sla_seconds = sla_minutes * 60
    waiting_seconds = max(0.0, float(waiting_seconds))
    deadline_at = opened_at + timedelta(minutes=sla_minutes, seconds=waiting_seconds)
    total_elapsed = (db_now - opened_at).total_seconds()
    active_elapsed = max(0.0, total_elapsed - waiting_seconds)
    elapsed_ratio = active_elapsed / sla_seconds
    paused = status in PAUSED_STATUSES

    if elapsed_ratio < GREEN_BELOW:
        color = "green"
    elif elapsed_ratio <= 1.0:
        color = "yellow"
    else:
        color = "red"
    if paused and color == "red":
        color = "yellow"

    return SlaAssessment(
        deadline_at=deadline_at,
        elapsed_ratio=round(elapsed_ratio, 4),
        color=color,
        paused=paused,
        explanation=_explanation(
            priority=priority,
            status=status,
            total_elapsed_seconds=total_elapsed,
            overdue_seconds=active_elapsed - sla_seconds,
            paused=paused,
        ),
        basis=domain_sla.basis_for(priority) if domain_sla is not None else "",
    )


def attention_sort_key(
    *,
    priority: str,
    opened_at: datetime,
    sla: SlaAssessment,
    case_id: str = "",
) -> tuple:
    """Deterministic queue order: mesma entrada, mesma fila.

    Uma fila, cada caso com o seu prazo: a pressao do prazo manda, nao o
    dominio nem so a prioridade.

    1. Estado do semaforo: vermelho, amarelo, verde ativos; pausados por
       ultimo (aguardam o cliente, o time nao tem acao).
    2. ``deadline_at`` crescente (prazo mais proximo primeiro; entre os
       estourados, o que estourou ha mais tempo). Todos os casos sao avaliados
       no mesmo ``db_now``, entao isso equivale a "tempo restante crescente"
       em unidade absoluta, comparavel entre prazos de horas e de dias.
    3. Peso de prioridade, depois mais antigo, depois ``case_id`` (desempate
       final, sem depender da ordem de entrada).
    """

    return (
        _severity_rank(sla),
        sla.deadline_at,
        -PRIORITY_WEIGHT.get(priority, PRIORITY_WEIGHT["normal"]),
        opened_at,
        case_id,
    )


def sort_by_attention(assessed: Iterable[tuple[Any, SlaAssessment]]) -> list[tuple[Any, SlaAssessment]]:
    """Order ``(case, sla)`` pairs for the console queue (``sort=attention``).

    ``case`` needs ``priority``, ``opened_at`` and ``case_id``. Pure: returns
    a new list and never touches the input.
    """

    return sorted(
        assessed,
        key=lambda item: attention_sort_key(
            priority=item[0].priority,
            opened_at=item[0].opened_at,
            sla=item[1],
            case_id=item[0].case_id,
        ),
    )


_SEVERITY_RANK = {"red": 0, "yellow": 1, "green": 2}
_PAUSED_RANK = len(_SEVERITY_RANK)


def _severity_rank(sla: SlaAssessment) -> int:
    if sla.paused:
        return _PAUSED_RANK
    return _SEVERITY_RANK.get(sla.color, _PAUSED_RANK - 1)


def matches_color_filter(sla: SlaAssessment, color: str) -> bool:
    """``paused`` is its own bucket; the traffic-light colors exclude it."""

    if color == "paused":
        return sla.paused
    return sla.color == color and not sla.paused


def _sla_minutes(priority: str, settings: Any, domain_sla: DomainSla | None = None) -> int:
    by_priority = {
        "urgent": getattr(settings, "support_sla_minutes_urgent", 60),
        "high": getattr(settings, "support_sla_minutes_high", 120),
        "normal": getattr(settings, "support_sla_minutes_normal", 480),
        "low": getattr(settings, "support_sla_minutes_low", 1440),
    }
    if domain_sla is not None:
        by_priority.update(domain_sla.minutes_by_priority)
    return int(by_priority.get(priority, by_priority["normal"]))


def _explanation(
    *,
    priority: str,
    status: str,
    total_elapsed_seconds: float,
    overdue_seconds: float,
    paused: bool,
) -> str:
    """Staff-facing pt-BR completo (ortografia plena, como o resto do produto)."""

    label = PRIORITY_LABEL_PT_BR.get(priority, priority)
    opened = f"aberto há {_format_duration(total_elapsed_seconds)}"
    if paused:
        waiting = PAUSED_EXPLANATION.get(status, "aguardando cliente")
        return f"{label}, {opened}, {waiting}"
    if overdue_seconds > 0:
        return f"{label}, {opened}, prazo estourado há {_format_duration(overdue_seconds)}"
    return f"{label}, {opened}, prazo em {_format_duration(-overdue_seconds)}"


def _format_duration(seconds: float) -> str:
    total_minutes = int(max(0, seconds) // 60)
    if total_minutes < 1:
        return "menos de 1min"
    days, remainder = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    if days > 0:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours > 0:
        return f"{hours}h{minutes:02d}" if minutes else f"{hours}h"
    return f"{total_minutes}min"
