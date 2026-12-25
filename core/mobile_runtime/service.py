# Path: C:\ProgramasGodMode\DGM-MAT\core\mobile_runtime\service.py
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import unicodedata
from uuid import uuid4
from typing import Any

from .intent import IntentInterpreter
from .models import IntentResult
from .store import ConversationStore
from core.autonomy.mission_engine import mission_engine
from core.autonomy.mission_intent_router import classify_mission_intent


class MobileConversationService:
    """Conversation surface: durable thread + intent + lightweight local AI response."""

    def __init__(self, store: ConversationStore | None = None) -> None:
        self.store = store or ConversationStore()
        self.intent = IntentInterpreter()
        self.auto_help_worker = None
        self._provider_rate_control = None
        self._provider_rate_lock = threading.Lock()
        self._last_local_llm_status: dict[str, Any] | None = None

    def create_thread(self, title: str = "Nova conversa", **kwargs: Any) -> dict[str, Any]:
        return self.store.create_thread(title, **kwargs).to_dict()

    def list_threads(self) -> list[dict[str, Any]]:
        return [thread.to_dict() for thread in self.store.list_threads()]

    def conversation_store_diagnostic(self) -> dict[str, Any]:
        return self.store.health_diagnostic()

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        self._refresh_mission_updates(thread_id)
        thread = self.store.get_thread(thread_id)
        return thread.to_dict() if thread else None

    def _refresh_mission_updates(self, thread_id: str) -> None:
        """Append one durable conversation update when a linked mission changes state."""
        thread = self.store.get_thread(thread_id)
        if thread is None:
            return

        tracked: dict[str, tuple[str | None, str | None]] = {}
        for message in reversed(thread.messages):
            metadata = message.metadata if isinstance(message.metadata, dict) else {}
            mission_id = metadata.get("mission_update_for") or metadata.get("mission_id")
            if isinstance(mission_id, str) and mission_id and mission_id not in tracked:
                tracked[mission_id] = (
                    metadata.get("mission_status"),
                    metadata.get("action_status"),
                )

        for mission_id, previous in tracked.items():
            if not re.fullmatch(r"mission_[0-9a-f]{8}", mission_id):
                continue
            try:
                mission = mission_engine._reload_mission_checkpoint(mission_id)
                if mission is None:
                    continue
                status_value = getattr(mission.status, "value", mission.status)
                mission_status = str(status_value) if status_value is not None else None
                action_status = None
                action_id = mission.metadata.get("action_id") if isinstance(mission.metadata, dict) else None
                queue = getattr(mission_engine, "action_queue", None)
                get_action = getattr(queue, "get_action", None)
                if isinstance(action_id, int) and not isinstance(action_id, bool) and callable(get_action):
                    action = get_action(action_id)
                    if isinstance(action, dict):
                        raw_action_status = action.get("status")
                        action_status = str(getattr(raw_action_status, "value", raw_action_status)) if raw_action_status is not None else None
                current = (mission_status, action_status)
                if current == previous or not mission_status:
                    continue
                response = self._mission_status_update(mission_id, mission, mission_status, action_status)
                if not response:
                    continue
                self.store.append_message(
                    thread_id,
                    "assistant",
                    response,
                    metadata={
                        "mission_update_for": mission_id,
                        "mission_status": mission_status,
                        "action_status": action_status,
                        "source": "dgm-mat-mission-checkpoint",
                    },
                )
            except Exception:
                # Conversation reads must remain available if a mission checkpoint is damaged.
                continue

    @staticmethod
    def _mission_status_update(
        mission_id: str,
        mission: Any,
        mission_status: str,
        action_status: str | None,
    ) -> str | None:
        """Describe only the durable state observed; never infer successful execution."""
        if mission_status == "COMPLETED":
            metadata = mission.metadata if isinstance(mission.metadata, dict) else {}
            result = metadata.get("result") if isinstance(metadata.get("result"), dict) else {}
            summary = result.get("summary")
            output = result.get("output") or metadata.get("output")
            detail = summary.strip() if isinstance(summary, str) and summary.strip() else ""
            if not detail and isinstance(output, str) and output.strip():
                detail = output.strip()[:1200]
            suffix = f" Resultado registado: {detail}" if detail else " O checkpoint terminal est\u00e1 guardado; consulta o resultado persistido para os detalhes."
            return f"A miss\u00e3o {mission_id} foi conclu\u00edda segundo o checkpoint persistido.{suffix}"
        if mission_status == "FAILED":
            error = getattr(mission, "error", None)
            if not error and isinstance(getattr(mission, "metadata", None), dict):
                result = mission.metadata.get("result")
                if isinstance(result, dict):
                    error = result.get("summary") or result.get("error")
            detail = f" Motivo registado: {str(error)[:700]}" if error else ""
            return f"A miss\u00e3o {mission_id} terminou com falha. N\u00e3o foi repetida automaticamente.{detail}"
        if mission_status == "CANCELLED":
            return f"A miss\u00e3o {mission_id} foi cancelada. N\u00e3o foi retomada automaticamente."
        if mission_status == "RUNNING":
            return f"A miss\u00e3o {mission_id} est\u00e1 em execu\u00e7\u00e3o. Ainda n\u00e3o existe resultado final confirmado."
        if mission_status in {"QUEUED", "APPROVAL_PENDING"}:
            if action_status == "APPROVED":
                return f"A aprova\u00e7\u00e3o da miss\u00e3o {mission_id} foi registada. Aguarda o trabalhador governado; ainda n\u00e3o declaro execu\u00e7\u00e3o."
            return f"A miss\u00e3o {mission_id} continua pendente ({action_status or mission_status}). N\u00e3o foi declarada como executada."
        return None

    @staticmethod
    def _is_continuation_message(content: str) -> bool:
        if not isinstance(content, str):
            return False
        normalized = unicodedata.normalize("NFKD", content.casefold())
        normalized = "".join(char for char in normalized if not unicodedata.combining(char))
        normalized = re.sub(r"[^a-z0-9]+", " ", normalized).strip()
        return bool(re.fullmatch(
            r"(?:(?:ok|certo|entao|perfeito|boa)\s+)?"
            r"(?:(?:irmao|amigao)\s+)?"
            r"(?:avanca|continua|prossegue|segue|procede|vai em frente|segue em frente|"
            r"faz isso|go ahead|continue|proceed)"
            r"(?:\s+(?:irmao|amigao|com forca total|full force|o trabalho|em frente|ai))?",
            normalized,
        ))

    def _resolve_followup_context(self, thread: Any, content: str) -> dict[str, Any] | None:
        """Resolve short continuation commands without duplicating an active mission."""
        if not self._is_continuation_message(content):
            return None

        messages = list(getattr(thread, "messages", []))
        for index in range(len(messages) - 1, -1, -1):
            previous = messages[index]
            if getattr(previous, "role", None) != "user":
                continue
            metadata = previous.metadata if isinstance(previous.metadata, dict) else {}
            intent_data = metadata.get("intent") if isinstance(metadata.get("intent"), dict) else {}
            decision_data = metadata.get("mission_decision") if isinstance(metadata.get("mission_decision"), dict) else {}
            intent_name = intent_data.get("intent")
            actionable = (
                intent_data.get("execution_candidate") is True
                or intent_name in {"audit", "repair", "implement", "sync", "deploy", "research", "conversation_search"}
                or decision_data.get("supported") is True
            )
            if not actionable:
                continue

            linked_reply = None
            for reply in messages[index + 1:]:
                if getattr(reply, "role", None) == "assistant":
                    reply_metadata = reply.metadata if isinstance(reply.metadata, dict) else {}
                    if (
                        reply_metadata.get("mission_id")
                        or reply_metadata.get("mission_update_for")
                        or reply_metadata.get("auto_help_request_id")
                    ):
                        linked_reply = dict(reply_metadata)
                        if linked_reply.get("mission_update_for"):
                            linked_reply["mission_id"] = linked_reply["mission_update_for"]
            linked_reply = linked_reply or {}
            mission_id = linked_reply.get("mission_id")
            if isinstance(mission_id, str) and re.fullmatch(r"mission_[0-9a-f]{8}", mission_id):
                mission_status = linked_reply.get("mission_status")
                action_status = linked_reply.get("action_status")
                if mission_status in {"CREATED", "QUEUED", "APPROVAL_PENDING", "RUNNING"} or action_status in {"QUEUED", "APPROVED", "RUNNING"}:
                    return {
                        "mode": "active",
                        "goal": previous.content,
                        "source_message_id": previous.id,
                        "mission_id": mission_id,
                        "mission_status": mission_status,
                        "action_status": action_status,
                        "mission_requires_approval": bool(linked_reply.get("mission_requires_approval")),
                    }
                return {
                    "mode": "clarify",
                    "goal": previous.content,
                    "source_message_id": previous.id,
                    "mission_id": mission_id,
                    "message": (
                        f"A miss\u00e3o anterior {mission_id} j\u00e1 terminou "
                        f"({mission_status or 'estado desconhecido'}). "
                        "Qual \u00e9 o pr\u00f3ximo objetivo que queres que eu execute?"
                    ),
                }

            return {
                "mode": "reuse",
                "goal": previous.content,
                "source_message_id": previous.id,
            }

        return {
            "mode": "clarify",
            "goal": content,
            "source_message_id": None,
            "message": (
                "Queres que eu continue, mas n\u00e3o encontrei uma miss\u00e3o anterior "
                "associada a esta conversa. Qual \u00e9 o projeto ou objetivo que devo retomar?"
            ),
        }

    def set_thread_status(self, thread_id: str, status: str) -> dict[str, Any]:
        return self.store.set_status(thread_id, status).to_dict()

    def rename(self, thread_id: str, title: str) -> dict[str, Any]:
        return self.store.rename(thread_id, title).to_dict()

    def append_transcript_entry(
        self,
        thread_id: str,
        role: str,
        content: str,
    ) -> dict[str, Any]:
        """Persist an already-produced transcript entry without interpreting or dispatching it."""
        from dataclasses import asdict

        normalized_role = role.strip().casefold() if isinstance(role, str) else ""
        if normalized_role not in {"user", "assistant", "system"}:
            raise ValueError("Transcript role must be user, assistant or system.")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("A non-empty transcript entry is required.")
        normalized_content = content.strip()
        if len(normalized_content) > 20000:
            raise ValueError("Transcript entry exceeds the 20000-character limit.")
        message = self.store.append_message(
            thread_id,
            normalized_role,
            normalized_content,
            metadata={"source": "desktop-cockpit-transcript"},
        )
        return {"thread_id": thread_id, "message": asdict(message)}

    def append_user_message(self, thread_id: str, content: str) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip():
            raise ValueError("A non-empty user message is required.")
        self._refresh_mission_updates(thread_id)
        thread = self.store.get_thread(thread_id)
        if thread is None:
            raise KeyError(thread_id)

        followup = self._resolve_followup_context(thread, content)
        followup_mode = followup.get("mode") if followup else None
        effective_goal = (
            followup.get("goal")
            if followup and followup_mode in {"reuse", "active", "clarify"}
            else content
        )
        if not isinstance(effective_goal, str) or not effective_goal.strip():
            effective_goal = content
        result = self.intent.interpret(effective_goal)
        mission_decision = classify_mission_intent(effective_goal)
        followup_metadata = {
            "mode": followup_mode,
            "source_message_id": followup.get("source_message_id") if followup else None,
            "related_mission_id": followup.get("mission_id") if followup else None,
        } if followup else None
        user_metadata = {
            "intent": result.to_dict(),
            "mission_decision": mission_decision.to_dict(),
        }
        if followup_metadata:
            user_metadata["followup"] = followup_metadata
            if effective_goal != content:
                user_metadata["resolved_goal"] = effective_goal
        self.store.append_message(thread_id, "user", content, metadata=user_metadata)

        if thread.title == "Nova conversa":
            auto_title = self._suggest_title(content, result)
            self.store.rename(thread_id, auto_title)

        if result.project_hint or result.repository_hint:
            self.store.update_context(
                thread_id,
                project=result.project_hint,
                repository=result.repository_hint,
            )

        mission_id = None
        mission_status = None
        action_status = None
        mission_requires_approval = False
        auto_help_request_id = None

        if followup_mode == "active":
            mission_id = followup.get("mission_id")
            mission_status = followup.get("mission_status")
            action_status = followup.get("action_status")
            mission_requires_approval = bool(followup.get("mission_requires_approval"))
            status_label = action_status or mission_status or "estado desconhecido"
            response_text = (
                f"Entendi a continua\u00e7\u00e3o. J\u00e1 existe a miss\u00e3o {mission_id} "
                f"({status_label}); n\u00e3o criei uma miss\u00e3o duplicada. "
                "Acompanho o mesmo trabalho e atualizo esta conversa quando o checkpoint mudar."
            )
        elif followup_mode == "clarify":
            response_text = followup["message"]
        else:
            if mission_decision.supported:
                mission = mission_engine.create_mission(
                    goal=effective_goal,
                    description=mission_decision.reason,
                )
                mission_id = mission.mission_id
                mission_requires_approval = bool(mission_decision.requires_approval)
                mission_status = getattr(mission.status, "value", mission.status)
                action_id = getattr(mission, "metadata", {}).get("action_id")
                action_queue = getattr(mission_engine, "action_queue", None)
                get_action = getattr(action_queue, "get_action", None)
                if isinstance(action_id, int) and not isinstance(action_id, bool) and callable(get_action):
                    action = get_action(action_id)
                    if isinstance(action, dict):
                        raw_status = action.get("status")
                        action_status = getattr(raw_status, "value", raw_status)
                current_mission = getattr(mission_engine, "active_missions", {}).get(mission_id)
                if current_mission is not None:
                    mission_status = getattr(current_mission.status, "value", current_mission.status)

            if mission_id:
                if action_status == "APPROVED":
                    approval_source = (
                        "A aprova\u00e7\u00e3o expl\u00edcita foi registada e a miss\u00e3o foi encaminhada para execu\u00e7\u00e3o."
                        if mission_requires_approval
                        else "O handler read-only foi aprovado automaticamente pela allowlist e encaminhado para execu\u00e7\u00e3o."
                    )
                    response_text = (
                        f"Miss\u00e3o {mission_id} registada ({mission_decision.intent}). "
                        + approval_source
                        + " O resultado ainda n\u00e3o foi confirmado."
                    )
                elif action_status == "RUNNING":
                    response_text = (
                        f"Miss\u00e3o {mission_id} registada ({mission_decision.intent}) e em execu\u00e7\u00e3o "
                        "no trabalhador governado. Ainda n\u00e3o declaro conclus\u00e3o."
                    )
                elif action_status == "COMPLETED":
                    response_text = (
                        f"A a\u00e7\u00e3o da miss\u00e3o {mission_id} terminou na fila governada. "
                        "Consulta o resultado persistido antes de considerar o trabalho validado."
                    )
                elif action_status == "FAILED":
                    response_text = (
                        f"A miss\u00e3o {mission_id} falhou no trabalhador governado. "
                        "O erro e o estado foram preservados para diagn\u00f3stico; n\u00e3o houve repeti\u00e7\u00e3o autom\u00e1tica."
                    )
                elif mission_requires_approval or action_status == "QUEUED":
                    response_text = (
                        f"Miss\u00e3o {mission_id} registada ({mission_decision.intent}) e pendente de aprova\u00e7\u00e3o. "
                        "N\u00e3o foi executada qualquer a\u00e7\u00e3o."
                    )
                else:
                    response_text = (
                        f"Miss\u00e3o {mission_id} registada ({mission_decision.intent}); "
                        f"estado atual: {mission_status or 'desconhecido'}. "
                        "N\u00e3o afirmo conclus\u00e3o sem resultado persistido."
                    )
            elif result.execution_candidate or result.intent in {"status", "research", "memory"}:
                response_text = self._unsupported_mission_response(result, mission_decision)
                if followup_mode == "reuse":
                    response_text = (
                        "Percebi que a tua continuação se refere ao pedido anterior. "
                        + response_text
                    )
            else:
                response_text = self._generate_response(thread_id, result)

        # Unsupported actionable requests remain non-executable, but can ask the
        # allowlisted free Hub providers for a consultative plan in the background.
        if (
            followup_mode not in {"active", "clarify"}
            and mission_id is None
            and not mission_decision.supported
            and result.intent in {"repair", "implement", "deploy", "sync", "audit", "research"}
            and self.auto_help_worker is not None
        ):
            try:
                help_request = self.auto_help_worker.enqueue(
                    thread_id=thread_id,
                    goal=effective_goal,
                    reason=mission_decision.reason,
                )
                auto_help_request_id = help_request.get("request_id")
                help_status = help_request.get("status")
                if help_request.get("duplicate"):
                    if help_request.get("cached_response"):
                        response_text += (
                            "\n\nJ\u00e1 existe uma consulta recente para este pedido. "
                            "Reutilizei o resultado guardado e n\u00e3o voltei a chamar os fornecedores."
                        )
                    else:
                        response_text += (
                            f"\n\nJ\u00e1 existe uma consulta {auto_help_request_id} "
                            f"com estado {help_status}; n\u00e3o criei outra nem repeti o pedido."
                        )
                elif help_status == "PENDING":
                    labels = {
                        "kilo": "Kilo",
                        "llm7": "LLM7",
                        "codex": "Codex",
                        "claude": "Claude Code",
                    }
                    selected = tuple(getattr(self.auto_help_worker, "providers", ()))
                    provider_names = [labels[item] for item in selected if item in labels]
                    if len(provider_names) == 2:
                        provider_label = " e ".join(provider_names)
                    elif provider_names:
                        provider_label = ", ".join(provider_names)
                    else:
                        provider_label = "os fornecedores gratuitos autorizados"
                    response_text += (
                        f"\n\nRegistei a consulta gratuita {auto_help_request_id}. "
                        f"O DGM-MAT vai pedir uma segunda opinião a {provider_label} em segundo plano. "
                        "As respostas serão guardadas nesta thread como sugestões não verificadas; "
                        "não autorizam execução nem alterações."
                    )
                elif help_status == "BLOCKED_SECRET_CONTENT":
                    response_text += (
                        "\n\nA consulta externa foi bloqueada porque o pedido parece conter "
                        "credenciais ou segredos. N\u00e3o foi enviado a nenhum fornecedor."
                    )
                elif help_status == "DISABLED":
                    response_text += (
                        "\n\nA ajuda externa autom\u00e1tica est\u00e1 desligada; o pedido ficou guardado "
                        "e n\u00e3o foi enviado a fornecedores."
                    )
                elif help_status == "BLOCKED_NO_FREE_PROVIDER":
                    response_text += (
                        "\n\nN\u00e3o h\u00e1 fornecedor gratuito autorizado configurado. "
                        "N\u00e3o foi feita qualquer chamada externa."
                    )
            except Exception as exc:
                response_text += (
                    f"\n\nN\u00e3o consegui registar a consulta externa ({type(exc).__name__}); "
                    "n\u00e3o foi feita qualquer chamada nem repeti\u00e7\u00e3o autom\u00e1tica."
                )

        assistant_metadata = {
            "intent": result.to_dict(),
            "mission_decision": mission_decision.to_dict(),
            "mission_id": mission_id,
            "mission_status": mission_status,
            "action_status": action_status,
            "mission_requires_approval": mission_requires_approval,
            "auto_help_request_id": auto_help_request_id,
            "source": "dgm-mat-mobile-runtime",
        }
        if self._last_local_llm_status is not None:
            assistant_metadata["local_provider"] = dict(self._last_local_llm_status)
        if followup_metadata:
            assistant_metadata["followup"] = followup_metadata
            if effective_goal != content:
                assistant_metadata["resolved_goal"] = effective_goal
        self.store.append_message(thread_id, "assistant", response_text, metadata=assistant_metadata)
        updated = self.store.get_thread(thread_id)
        return {
            "thread": updated.to_dict() if updated else None,
            "intent": result.to_dict(),
            "mission_decision": mission_decision.to_dict(),
            "mission_id": mission_id,
            "mission_status": mission_status,
            "action_status": action_status,
            "mission_requires_approval": mission_requires_approval,
            "auto_help_request_id": auto_help_request_id,
            "resolved_goal": effective_goal if followup_mode == "reuse" else None,
            "followup_mode": followup_mode,
            "message": response_text,
        }

    def _unsupported_mission_response(self, intent: IntentResult, decision: Any) -> str:
        if intent.intent == "status":
            return (
                "Pedido de estado guardado na thread, mas não corresponde a um diagnóstico "
                "registado. Experimenta: 'estado do PC', 'estado do repositório DGM-MAT' "
                "ou 'estado do Ollama'. Não foi executado nenhum comando."
            )
        if intent.intent == "memory":
            return (
                "A mensagem ficou guardada nesta conversa, mas não foi promovida à memória "
                "persistente. Essa operação ainda não tem um handler de memória ligado ao runtime."
            )
        if intent.intent == "research":
            return (
                "A pesquisa foi registada na thread, mas não encontrei um handler local compatível "
                "com o âmbito pedido. Não foi feita pesquisa externa nem executado qualquer comando."
            )
        return (
            f"Pedido reconhecido como '{intent.intent}', mas o DGM-MAT não tem um executor "
            f"registado para esta operação ({decision.reason}). Não foi criada missão nem "
            "executada qualquer alteração. Os handlers read-only suportados continuam disponíveis."
        )

    def _suggest_title(self, content: str, intent: IntentResult) -> str:
        cleaned = " ".join(content.strip().split())
        if len(cleaned) <= 48:
            return cleaned
        return cleaned[:45].rstrip() + "..."

    def _generate_response(self, thread_id: str, intent: IntentResult) -> str:
        thread = self.store.get_thread(thread_id)
        self._last_local_llm_status = None
        if thread is None:
            return "A thread deixou de existir."

        if intent.intent == "chat":
            governed_response = self._try_governed_provider_chat(thread, intent)
            if governed_response:
                return governed_response

        llm_response = self._try_local_llm(thread, intent)
        if llm_response:
            return llm_response

        if intent.intent == "status":
            return "Percebi. Vou tratar isto como pedido de estado real do DGM-MAT e manter esta conversa como a thread de trabalho."
        if intent.intent == "sync":
            return "Percebi. O objetivo é sincronizar PC, telemóvel, GitHub, memória e rendezvous sem transformar a Vercel no plano de execução."
        if intent.intent == "implement":
            return "Percebi o objetivo e mantenho-o nesta thread. A implementação fica como candidata de execução; ações destrutivas ou irreversíveis continuam a exigir aprovação."
        if intent.intent == "audit":
            return "Percebi. Vou tratar isto como uma auditoria baseada na realidade do código, documentação e estado dos repositórios."
        if intent.intent == "repair":
            return "Percebi. Vou tratar isto como reparação controlada, preservando contexto, provas e checkpoints."
        if intent.intent == "research":
            return "Percebi. Vou tratar isto como investigação e manter as conclusões ligadas à thread."
        if intent.intent == "memory":
            return "Percebi. Isto deve ficar associado à memória persistente, não apenas à conversa."
        if intent.intent == "deploy":
            return "Percebi o pedido de publicação. Antes de um release efetivo, o cockpit deve mostrar a ação e pedir aprovação quando necessário."
        return "Percebi. Mantive a mensagem e o contexto nesta conversa para que o próximo pedido continue exatamente daqui."

    def governed_chat_status(self) -> dict[str, Any]:
        """Report opt-in governed-chat readiness without sending a chat-completion request."""
        enabled = os.getenv("DGM_MOBILE_GOVERNED_CHAT_ENABLED", "0").strip().casefold() in {"1", "true", "yes", "on"}
        provider_id = os.getenv("DGM_MOBILE_GOVERNED_PROVIDER", "ollama").strip() or "ollama"
        result = {
            "enabled": enabled,
            "provider_id": provider_id,
            "registered": False,
            "available": False,
            "policy": "explicit opt-in; verified free-tier providers only; no tools, shell or paid fallback",
        }
        if not enabled:
            result["reason"] = "disabled_by_configuration"
            return result
        if provider_id != "ollama":
            result["reason"] = "fallback_policy_free_local_only"
            return result
        try:
            from core.provider_sync.provider_registry import initialize_default_providers, provider_registry
            initialize_default_providers()
            provider = provider_registry.get_provider(provider_id)
            result["registered"] = provider is not None
            if provider is None:
                result["reason"] = "provider_not_registered"
                return result

            # Provider health is an observed fact, not a constructor default.
            # Refresh stale/missing observations only after explicit governed-chat opt-in.
            health_observation = None
            metrics = getattr(provider, "health_metrics", {})
            last_check = metrics.get("last_check", 0) if isinstance(metrics, dict) else 0
            last_attempt = metrics.get("last_check_attempt", 0) if isinstance(metrics, dict) else 0
            now = time.time()
            stale_observation = (
                isinstance(last_check, (int, float))
                and not isinstance(last_check, bool)
                and now - float(last_check) > 60
            )
            retry_window_elapsed = (
                isinstance(last_attempt, (int, float))
                and not isinstance(last_attempt, bool)
                and now - float(last_attempt) >= 30
            )
            if (not provider.is_available() or stale_observation) and retry_window_elapsed:
                health_check = getattr(provider, "check_health", None)
                if callable(health_check):
                    try:
                        observation = health_check()
                        health_observation = observation if isinstance(observation, dict) else None
                    except Exception:
                        # Readiness stays false; the chat request path remains fail-closed.
                        pass

            result["available"] = bool(provider.is_available())
            result["health_provenance"] = (
                health_observation.get("provenance")
                if isinstance(health_observation, dict) and isinstance(health_observation.get("provenance"), dict)
                else None
            )
            result["provenance"] = (
                dict(provider.execution_provenance)
                if isinstance(getattr(provider, "execution_provenance", None), dict)
                else None
            )
            if not result["available"]:
                result["reason"] = (
                    health_observation.get("reason")
                    or health_observation.get("error_code")
                    or getattr(provider, "availability_reason", None)
                    or "provider_not_healthy_or_quota_unavailable"
                )
            else:
                result["reason"] = "ready"
        except Exception as exc:
            result["reason"] = f"readiness_check_failed:{type(exc).__name__}"
        return result

    def _try_governed_provider_chat(self, thread: Any, intent: IntentResult) -> str | None:
        """Use only an explicitly enabled, policy-governed free provider for ordinary chat."""
        if os.getenv("DGM_MOBILE_GOVERNED_CHAT_ENABLED", "0").strip().casefold() not in {"1", "true", "yes", "on"}:
            return None
        provider_id = os.getenv("DGM_MOBILE_GOVERNED_PROVIDER", "ollama").strip() or "ollama"
        if provider_id != "ollama":
            return None
        try:
            from core.mobile_runtime.auto_help import _contains_secret
            from core.governance.provider_rate_control import ProviderRateControl
            from core.provider_sync.governed_provider_service import GovernedProviderService
            from core.provider_sync.provider_request_policy import ProviderRequestPolicy
            from core.provider_sync.provider_registry import initialize_default_providers, provider_registry

            history = thread.messages[-8:]
            normalized: list[dict[str, str]] = []
            system_prompt = (
                "?s o assistente conversacional do DGM-MAT. Responde sempre em Portugu?s de Portugal. "
                "Mant?m continuidade com o hist?rico e usa o projeto/reposit?rio indicados. "
                "N?o afirmes que executaste, alteraste, testaste ou publicaste algo sem confirma??o expl?cita "
                "do runtime. N?o executes ferramentas: este canal ? apenas conversa. "
                "Se o pedido exigir uma a??o, explica que ser? encaminhado pelo fluxo de miss?es governado; "
                "n?o inventes permiss?es, estado, resultados ou capacidades. "
                f"Projeto: {thread.project or 'n?o indicado'}. "
                f"Reposit?rio: {thread.repository or 'n?o indicado'}. "
                f"Inten??o determin?stica observada: {intent.intent}."
            )
            if _contains_secret(system_prompt):
                return None
            normalized.append({"role": "system", "content": system_prompt})
            total_chars = len(system_prompt)
            for item in history:
                role = getattr(item, "role", None)
                content = getattr(item, "content", None)
                if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
                    continue
                content = content.strip()
                if _contains_secret(content):
                    return None
                content = content[-1400:]
                if total_chars + len(content) > 7600:
                    continue
                normalized.append({"role": role, "content": content})
                total_chars += len(content)
            if len(normalized) < 2:
                return None

            initialize_default_providers()
            provider = provider_registry.get_provider(provider_id)
            if provider is None:
                return None
            if (
                getattr(provider, "transport_configured", False) is not True
                or getattr(provider, "local_only", False) is not True
                or provider.config.get("billing_mode") != "local_only"
                or provider.config.get("cost_verified") is not True
            ):
                return None
            if (
                getattr(provider, "requires_governed_request_id", False) is True
                and provider.is_available() is not True
            ):
                health_check = getattr(provider, "check_health", None)
                if not callable(health_check):
                    return None
                observation = health_check()
                if not isinstance(observation, dict) or observation.get("available") is not True:
                    return None
            with self._provider_rate_lock:
                if self._provider_rate_control is None:
                    self._provider_rate_control = ProviderRateControl(max_requests=10)
                rate_control = self._provider_rate_control
            service = GovernedProviderService(
                ProviderRequestPolicy(provider_registry, rate_control),
                timeout_seconds=35.0,
            )
            request_id = f"mobile-{thread.id}-{uuid4().hex[:16]}"
            execution = asyncio.run(service.execute_chat(
                provider_id=provider_id,
                request_id=request_id,
                messages=normalized,
            ))
            if execution.success and isinstance(execution.response, str) and execution.response.strip():
                return execution.response.strip()
            return None
        except Exception:
            return None

    def _try_local_llm(self, thread: Any, intent: IntentResult) -> str | None:
        """Use only the explicitly enabled, bounded loopback Ollama provider."""
        from core.providers.local.ollama_adapter import (
            OllamaError,
            OllamaNotConfiguredError,
            OllamaProvider,
        )

        self._last_local_llm_status = {
            "provider": "ollama", "available": False,
            "reason": "not_checked", "provenance": None,
        }
        try:
            provider = OllamaProvider.from_environment()
        except OllamaNotConfiguredError as exc:
            reason = "disabled" if "ENABLED" in str(exc) else "configuration_incomplete"
            self._last_local_llm_status.update({"reason": reason, "error": str(exc)})
            return None
        except (TypeError, ValueError) as exc:
            self._last_local_llm_status.update({
                "reason": "invalid_configuration", "error": str(exc),
            })
            return None

        health = provider.check_health()
        if health.get("available") is not True:
            self._last_local_llm_status.update({
                "reason": health.get("error_code") or "provider_unavailable",
                "model": health.get("model"),
                "error": health.get("error"),
            })
            return None

        history = thread.messages[-10:]
        transcript = "\n".join(
            f"{message.role.upper()}: {message.content}" for message in history
        )
        prompt = (
            "You are the lightweight local assistant inside DGM-MAT. "
            "Reply in European Portuguese. Preserve the user's intent. "
            "Do not claim an action was executed unless the runtime explicitly says so.\n\n"
            f"Detected intent: {intent.intent}\n"
            f"Project: {thread.project or 'unknown'}\n"
            f"Repository: {thread.repository or 'unknown'}\n"
            f"Conversation:\n{transcript}\n\nAssistant:"
        )[-11000:]
        try:
            generated = provider.generate_with_metadata([
                {
                    "role": "system",
                    "content": "Responde em Português de Portugal. Não afirmes ações não executadas.",
                },
                {"role": "user", "content": prompt},
            ], num_ctx=1024, num_predict=256)
            answer = generated.get("response") if isinstance(generated, dict) else None
            provenance = generated.get("provenance") if isinstance(generated, dict) else None
            if not isinstance(answer, str) or not answer.strip() or not isinstance(provenance, dict):
                self._last_local_llm_status.update({
                    "reason": "invalid_provider_response",
                    "model": provider.config.get("model"),
                })
                return None
            self._last_local_llm_status.update({
                "available": True,
                "reason": "ready",
                "model": provider.config.get("model"),
                "provenance": provenance,
            })
            return answer.strip()
        except (OllamaError, ValueError) as exc:
            self._last_local_llm_status.update({
                "reason": type(exc).__name__,
                "model": provider.config.get("model"),
                "error": str(exc),
            })
            return None
