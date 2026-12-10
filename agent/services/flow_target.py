"""Job-local routing metadata; never part of a Google payload."""
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator


def staging_explicit_tab_enabled():
    return (os.environ.get('FLOW_PHASED_LIVE_STAGING_EXPLICIT_TAB') == 'ACCOUNT_UNVERIFIED_ACCEPTED'
            and os.environ.get('API_PORT') == '18100'
            and os.environ.get('WS_PORT') == '19222'
            and os.environ.get('API_HOST') == '127.0.0.1'
            and os.environ.get('WS_HOST') == '127.0.0.1')


def production_explicit_tab_enabled():
    # Deliberate, separate Production opt-in for the non-/u/N/ ("account-unverified")
    # tab binding. Default OFF: FLOW_PROD_EXPLICIT_TAB is unset on a normal Production
    # boot, so this is False and only the verified /u/N/ path remains. Turning it on
    # requires the exact acknowledgement token AND the pinned Production ports, so a
    # stray value — or the Staging opt-in — can never enable it, and it can never be
    # mistaken for the Staging runtime.
    return (os.environ.get('FLOW_PROD_EXPLICIT_TAB') == 'ACCOUNT_UNVERIFIED_ACCEPTED'
            and os.environ.get('API_PORT') == '8100'
            and os.environ.get('WS_PORT') == '9222'
            and os.environ.get('API_HOST') == '127.0.0.1'
            and os.environ.get('WS_HOST') == '127.0.0.1')


def dev_explicit_tab_enabled():
    """Enable accountless explicit tabs only for the isolated DEV runtime."""
    return (os.environ.get('FLOW_DEV_EXPLICIT_TAB') == 'ACCOUNT_UNVERIFIED_ACCEPTED'
            and os.environ.get('API_PORT') == '8110'
            and os.environ.get('WS_PORT') == '9232'
            and os.environ.get('API_HOST') == '127.0.0.1'
            and os.environ.get('WS_HOST') == '127.0.0.1')


def explicit_tab_enabled():
    # /u/N/ account binding never consults this; it only widens the
    # account-unverified path to a runtime that explicitly opted in.
    return (staging_explicit_tab_enabled()
            or production_explicit_tab_enabled()
            or dev_explicit_tab_enabled())


class FlowTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: UUID
    account_path: str = Field(pattern=r"^(?:/u/(0|[1-9][0-9]*))?$")
    tab_id: int = Field(strict=True, ge=0)
    connection_id: UUID
    selected_url: str | None = None

    @model_validator(mode='after')
    def validate_account_binding(self):
        if self.account_path:
            if self.selected_url is not None:
                raise ValueError('Unexpected explicit-tab URL for account binding')
        elif (not explicit_tab_enabled()
              or self.selected_url != f'https://flow.google.com/project/{self.project_id}'):
            raise ValueError('Account-unverified tab binding is disabled or invalid')
        return self

    @model_serializer(mode='wrap')
    def _explicit_only(self, handler):
        # A /u/N/ binding has no selected_url. Serialising the implicit null made
        # a persisted binding differ from the one the operator selected.
        return {k: v for k, v in handler(self).items() if v is not None}


current_target = ContextVar("flow_target", default=None)


def target_value(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = json.loads(value)
    return FlowTarget.model_validate(value).model_dump(mode="json", exclude_none=True)


def target_json(value):
    value = target_value(value)
    return json.dumps(value, sort_keys=True) if value is not None else None


def account_verified(value) -> bool:
    """True only when the binding proves the Google account (``/u/N/``).

    The opt-in explicit-tab binding (``account_path == ''``) proves the exact tab
    URL, project UUID, tab id and connection — never the account. It is a
    conditional allowance and must stay labelled account-unverified wherever a
    binding is listed or shown.
    """
    return bool((value or {}).get('account_path'))


def check_project(value, project_id):
    value = target_value(value)
    if value and value["project_id"] != str(project_id).lower():
        raise ValueError("FLOW_TARGET_PROJECT_MISMATCH")
    return value


@contextmanager
def target_scope(value):
    token = current_target.set(target_value(value))
    try:
        yield
    finally:
        current_target.reset(token)
