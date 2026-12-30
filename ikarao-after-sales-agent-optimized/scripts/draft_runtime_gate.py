#!/usr/bin/env python3
"""Network-free smoke gate on the actual workbench image before traffic switch."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from app.agent_runner import AfterSalesAgentRunner, load_rules_and_skills
from app.config import PROJECT_ROOT, Settings
from app.llm_providers import BaseLLMProvider, LLMGenerationResult
from app.policy_sources import macos_metadata
from app.structured_kb import kb_status


async def verify():
    rules = PROJECT_ROOT/'rules'
    skills = PROJECT_ROOT/'skills'
    for root in ('app', 'rules', 'skills', 'scripts', 'mcp_servers', 'knowledge-base'):
        for path in (PROJECT_ROOT/root).rglob('*'):
            if macos_metadata(path.name):
                raise RuntimeError(f'Metadata in runtime source: {root}/{path.name}')
    required = [rules/'brand_tone_and_guardrails.md', rules/'support_workflow.md',
                skills/'app-6month-activation/SKILL.md', skills/'general-after-sales/SKILL.md',
                skills/'ikarao-evidence-extraction/SKILL.md']
    prompt = load_rules_and_skills(rules, skills)
    for path in required:
        text = path.read_text(encoding='utf-8').strip()
        if not text or text not in prompt:
            raise RuntimeError(f'Missing required policy content: {path.name}')
    kb = kb_status()
    if not kb['available'] or not kb['ready_count']:
        raise RuntimeError('Approved structured knowledge index could not be loaded')
    with TemporaryDirectory() as folder:
        temp = Path(folder)
        env = {'LLM_PROVIDER':'deepseek', 'STATE_BACKEND':'sqlite',
               'OPERATIONS_DB_PATH':str(temp/'ops.db'), 'SQLITE_DB_PATH':str(temp/'state.db'),
               'REVIEW_DB_PATH':str(temp/'review.db'), 'MAIL_ARCHIVE_DB_PATH':str(temp/'mail-archive.db')}
        with patch.dict(os.environ, env, clear=True), patch('dotenv.load_dotenv'):
            from app import main
            settings = replace(Settings.from_env(), lingxing_mcp_url='')
            provider = BaseLLMProvider(settings)
            body = 'Please send a photo of the serial number so our technical team can review the issue.'
            reply = {'status_label':'AI-Escalation','detected_category':'power','internal_summary':'Synthetic review only','draft_reply':body}
            provider.generate_with_tools = AsyncMock(return_value=LLMGenerationResult(
                json.dumps(reply), 'offline', 'synthetic', [], []))
            runner = AfterSalesAgentRunner(settings, provider=provider)
            with patch.object(main,'get_settings',return_value=settings), patch.object(main,'base_settings',return_value=settings), \
                    patch('app.customer_erp.prepare', new_callable=AsyncMock) as erp, \
                    patch('socket.socket.connect',side_effect=AssertionError('Network prohibited in draft smoke gate')) as connect, \
                    patch('socket.socket.connect_ex',side_effect=AssertionError('Network prohibited in draft smoke gate')) as connect_ex:
                result = await runner.process_ticket({'turns':[{'role':'customer','body':"My speaker won't turn on."}], 'reply_language':'en'})
            if (not provider.generate_with_tools.await_count or result.get('processing_error')
                    or not result.get('draft_reply') or erp.await_count or connect.call_count or connect_ex.call_count):
                raise RuntimeError('Isolated draft smoke gate did not produce a usable test draft')
    print(f'DRAFT_RUNTIME_OK policies={len(required)} kb_ready={kb["ready_count"]} synthetic_provider_calls={provider.generate_with_tools.await_count}')


if __name__ == '__main__':
    asyncio.run(verify())
