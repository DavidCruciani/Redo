from datetime import datetime, timezone

from sqlalchemy.orm import deferred

from .. import db


TASK_STATUSES = ("created", "ongoing", "review", "closed")
PROJECT_COLORS = ("pine", "iris", "sand", "lake")


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_time(value):
    return value.replace(tzinfo=timezone.utc).isoformat()


class Project(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.String(300), nullable=False, default="")
    directory = db.Column(db.Text, nullable=False, default="")
    codex_project_id = db.Column(db.String(36))
    color = db.Column(db.String(12), nullable=False, default="pine")

    def as_dict(self):
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "directory": self.directory, "color": self.color,
            "codex_project_id": self.codex_project_id,
        }


class CodexChat(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=False, index=True)
    title = db.Column(db.String(160), nullable=False)
    directory = db.Column(db.Text, nullable=False, default="")
    session_id = db.Column(db.String(36))
    codex_project_id = db.Column(db.String(36))
    state = db.Column(db.String(12), nullable=False, default="idle")
    error = db.Column(db.Text, nullable=False, default="")
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    unread_completion_id = db.Column(db.String(32))
    messages = db.relationship("ChatMessage", order_by="ChatMessage.id")
    llm = db.relationship("ChatModel", uselist=False, lazy="joined")
    change_sets = db.relationship("ChatChangeSet", order_by=lambda: ChatChangeSet.id.desc())

    @property
    def provider(self):
        return self.llm.provider if self.llm else "codex"

    @property
    def model(self):
        return self.llm.model if self.llm else ""

    @property
    def effort(self):
        return self.llm.reasoning.value if self.llm and self.llm.reasoning else None

    def as_dict(self, include_messages=False):
        data = {
            "id": self.id, "project_id": self.project_id, "title": self.title,
            "state": self.state, "updated_at": iso_time(self.updated_at),
            "task_id": self.task.id if self.task else None,
            "error": self.error, "directory": self.directory,
            "provider": self.provider, "model": self.model, "effort": self.effort,
            "codex_thread_id": self.session_id if self.provider == "codex" else None,
            "codex_project_id": self.codex_project_id,
        }
        if include_messages:
            data["unread_completion_id"] = self.unread_completion_id
            data["is_example"] = self.state == "example"
            data["change_sets"] = [changes.as_dict() for changes in self.change_sets]
            data["messages"] = [
                {"id": message.id, "role": message.role, "text": message.text}
                for message in self.messages
            ]
        return data


class ChatModel(db.Model):
    chat_id = db.Column(db.Integer, db.ForeignKey("codex_chat.id"), primary_key=True)
    provider = db.Column(db.String(12), nullable=False)
    model = db.Column(db.String(160), nullable=False, default="")
    reasoning = db.relationship("ChatEffort", uselist=False, lazy="joined")


class ChatEffort(db.Model):
    chat_id = db.Column(db.Integer, db.ForeignKey("chat_model.chat_id"), primary_key=True)
    value = db.Column(db.JSON, nullable=False)


class LLMSettings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(12), nullable=False)
    models = db.Column(db.JSON, nullable=False)
    ollama_url = db.Column(db.String(2048), nullable=False)
    suggest_followups = db.Column(db.Boolean, nullable=False, default=True)

    def model_for(self, provider):
        saved = self.models.get(provider, "")
        return saved.get("model", "") if isinstance(saved, dict) else saved

    def effort_for(self, provider):
        saved = self.models.get(provider)
        return saved.get("effort") if isinstance(saved, dict) else None


class Task(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=False, index=True)
    title = db.Column(db.String(160), nullable=False)
    description = db.Column(db.Text, nullable=False, default="")
    status = db.Column(db.String(12), nullable=False, default="created")
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime, default=lambda context: context.get_current_parameters()["created_at"],
        onupdate=utc_now,
    )
    chat_id = db.Column(db.Integer, db.ForeignKey("codex_chat.id"), unique=True)
    chat = db.relationship("CodexChat", backref=db.backref("task", uselist=False))

    def as_dict(self):
        return {
            "id": self.id, "title": self.title, "description": self.description,
            "status": self.status, "created_at": iso_time(self.created_at),
            "updated_at": iso_time(self.updated_at) if self.updated_at is not None else None,
            "chat_id": self.chat_id, "chat_title": self.chat.title if self.chat else None,
        }


class ChatMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    chat_id = db.Column(db.Integer, db.ForeignKey("codex_chat.id"), nullable=False, index=True)
    role = db.Column(db.String(12), nullable=False)
    text = db.Column(db.Text, nullable=False)
    suggestion = deferred(db.Column(db.String(180)))
    ollama_url = deferred(db.Column(db.String(2048)))


class ChatChangeSet(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    chat_id = db.Column(db.Integer, db.ForeignKey("codex_chat.id"), nullable=False, index=True)
    message_id = db.Column(db.Integer, db.ForeignKey("chat_message.id"))
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    limited = db.Column(db.Boolean, nullable=False, default=False)
    files = db.relationship("ChatFileChange", order_by="ChatFileChange.id", lazy="selectin")

    def as_dict(self):
        return {
            "id": self.id, "message_id": self.message_id,
            "created_at": iso_time(self.created_at), "limited": self.limited,
            "files": [file.as_dict() for file in self.files],
        }


class ChatFileChange(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    change_set_id = db.Column(db.Integer, db.ForeignKey("chat_change_set.id"), nullable=False, index=True)
    path = db.Column(db.Text, nullable=False)
    kind = db.Column(db.String(12), nullable=False)
    added = db.Column(db.Integer, nullable=False)
    removed = db.Column(db.Integer, nullable=False)
    note = db.Column(db.String(100), nullable=False)
    patch = deferred(db.Column(db.Text, nullable=False))

    def as_dict(self, include_patch=False):
        data = {
            "id": self.id, "path": self.path, "kind": self.kind,
            "added": self.added, "removed": self.removed, "note": self.note,
        }
        if include_patch:
            data["patch"] = self.patch
        return data
