"""Adapter from the UI's SQLite template store to the Agent's read-only port."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from agent.ports import TemplateCatalogError, WorkItemTemplateCandidate
from ui.services.work_item_template_store import (
    TemplateStoreError,
    WorkItemTemplateStore,
)


class AgentTemplateCatalog:
    def __init__(self, path: str | Path):
        self._path = path

    def list_visible_templates(self, *, project_id: str) -> list[WorkItemTemplateCandidate]:
        store = None
        try:
            try:
                store = WorkItemTemplateStore(self._path)
                return [
                    WorkItemTemplateCandidate(
                        template_id=item.template_id,
                        name=item.name,
                        description=item.description,
                        acceptance_criteria=item.acceptance_criteria,
                        keywords=item.keywords,
                        version=item.version,
                    )
                    for item in store.list_visible(project_id)
                ]
            finally:
                if store is not None:
                    store.close()
        except (OSError, sqlite3.Error, json.JSONDecodeError, TemplateStoreError) as exc:
            raise TemplateCatalogError('Template catalog is unavailable') from exc
