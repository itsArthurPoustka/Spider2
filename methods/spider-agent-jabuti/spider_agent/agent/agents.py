import base64
import json
import logging
import os
import re
import time
import uuid
from http import HTTPStatus
from io import BytesIO
from typing import Dict, List
from spider_agent.agent.prompts import BIGQUERY_SYSTEM, LOCAL_SYSTEM, DBT_SYSTEM, SNOWFLAKE_SYSTEM, REFERENCE_PLAN_SYSTEM, POSTGRES_SYSTEM
from spider_agent.agent.action import Action, Bash, Terminate, CreateFile, EditFile, LOCAL_DB_SQL, BIGQUERY_EXEC_SQL, SNOWFLAKE_EXEC_SQL, BQ_GET_TABLES, BQ_GET_TABLE_INFO, BQ_SAMPLE_ROWS
from spider_agent.envs.spider_agent import Spider_Agent_Env
from spider_agent.agent.models import ProviderInfraError, call_llm, get_last_llm_meta, get_last_llm_usage
from spider_agent.agent.provenance import detect_export_syntax


from openai import AzureOpenAI
from typing import Dict, List, Optional, Tuple, Any, TypedDict




logger = logging.getLogger("spider_agent")


class PromptAgent:
    def __init__(
        self,
        model="gpt-4",
        provider=None,
        base_url=None,
        api_key=None,
        max_tokens=1500,
        top_p=0.9,
        temperature=0.5,
        max_memory_length=10,
        max_steps=15,
        use_plan=False,
        max_tokens_param=None,
        *,
        model_call=None,
    ):
        
        self.model = model
        self.provider = provider
        self.base_url = base_url
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.top_p = top_p
        self.temperature = temperature
        self.max_tokens_param = max_tokens_param
        self.max_memory_length = max_memory_length
        self.max_steps = max_steps
        
        self.thoughts = []
        self.responses = []
        self.actions = []
        self.observations = []
        self.system_message = ""
        self.history_messages = []
        self.env = None
        self.codes = []
        self.work_dir = "/workspace"
        self.use_plan = use_plan
        self.model_call = model_call
        self.t_llm_ms = 0.0
        self.t_db_ms = 0.0
        self.tokens_prompt = 0
        self.tokens_completion = 0
        self.tokens_total = 0
        self.export_syntax = "NONE"
        self.last_llm_meta = {}
        self.llm_retries = 0
        
    def set_env_and_task(self, env: Spider_Agent_Env):
        self.env = env
        self.thoughts = []
        self.responses = []
        self.actions = []
        self.observations = []
        self.codes = []
        self.history_messages = []
        self.t_llm_ms = 0.0
        self.t_db_ms = 0.0
        self.tokens_prompt = 0
        self.tokens_completion = 0
        self.tokens_total = 0
        self.export_syntax = "NONE"
        self.last_llm_meta = {}
        self.llm_retries = 0
        # ─── JABUTI-SQL ADAPTATION ───────────────────────────────────────────
        # JABUTI-SQL JSONL uses 'question' as the field name, which happens to
        # be the same as Spider2-lite.  We add a fallback to 'instruction' for
        # robustness in case other benchmarks use a different field name.
        # ─────────────────────────────────────────────────────────────────────
        self.instruction = self.env.task_config.get('question', self.env.task_config.get('instruction', ''))

        if self.env.task_config['type'] == 'Bigquery':
            self._AVAILABLE_ACTION_CLASSES = [Bash, Terminate, BIGQUERY_EXEC_SQL, CreateFile, EditFile]
            action_space = "".join([action_cls.get_action_description() for action_cls in self._AVAILABLE_ACTION_CLASSES])
            self.system_message = BIGQUERY_SYSTEM.format(work_dir=self.work_dir, action_space=action_space, task=self.instruction, max_steps=self.max_steps)
        elif self.env.task_config['type'] == 'Snowflake':
            self._AVAILABLE_ACTION_CLASSES = [Bash, Terminate, SNOWFLAKE_EXEC_SQL, CreateFile, EditFile]
            action_space = "".join([action_cls.get_action_description() for action_cls in self._AVAILABLE_ACTION_CLASSES])
            self.system_message = SNOWFLAKE_SYSTEM.format(work_dir=self.work_dir, action_space=action_space, task=self.instruction, max_steps=self.max_steps)
        elif self.env.task_config['type'] == 'Local':
            self._AVAILABLE_ACTION_CLASSES = [Bash, Terminate, CreateFile, EditFile, LOCAL_DB_SQL]
            action_space = "".join([action_cls.get_action_description() for action_cls in self._AVAILABLE_ACTION_CLASSES])
            self.system_message = LOCAL_SYSTEM.format(work_dir=self.work_dir, action_space=action_space, task=self.instruction, max_steps=self.max_steps)
        # ─── JABUTI-SQL ADAPTATION ───────────────────────────────────────
        # JABUTI-SQL uses PostgreSQL, which is not natively supported by
        # spider-agent-lite's LOCAL_DB_SQL action (SQLite/DuckDB only).
        # Instead of adding a new POSTGRES_EXEC_SQL action class (which
        # would require changes across 5+ files), we use the existing Bash
        # action to run `psql` commands.  The POSTGRES_SYSTEM prompt guides
        # the agent to use psql for schema exploration and query execution.
        #
        # The Docker image `spider_agent_postgres-image` already has
        # PostgreSQL server + client installed.  The database is loaded
        # during container startup.
        #
        # Why Bash-only (no LOCAL_DB_SQL)?  LOCAL_DB_SQL's sql_template.py
        # uses Python's sqlite3/duckdb modules to run queries.  PostgreSQL
        # requires psycopg2, which is not in the template.  Using psql via
        # Bash is simpler and avoids template changes.
        # ─────────────────────────────────────────────────────────────────
        elif self.env.task_config.get('type') == 'PostgreSQL':
            self._AVAILABLE_ACTION_CLASSES = [Bash, Terminate, CreateFile, EditFile]
            action_space = "".join([action_cls.get_action_description() for action_cls in self._AVAILABLE_ACTION_CLASSES])
            self.system_message = POSTGRES_SYSTEM.format(
                work_dir=self.work_dir,
                action_space=action_space,
                task=self.instruction,
                max_steps=self.max_steps
            )
        elif self.env.task_config['type'] == 'DBT':
            self._AVAILABLE_ACTION_CLASSES = [Bash, Terminate, CreateFile, EditFile, LOCAL_DB_SQL]
            action_space = "".join([action_cls.get_action_description() for action_cls in self._AVAILABLE_ACTION_CLASSES])
            self.system_message = DBT_SYSTEM.format(work_dir=self.work_dir, action_space=action_space, task=self.instruction, max_steps=self.max_steps)
        
        if self.use_plan:
            self.system_message += REFERENCE_PLAN_SYSTEM.format(plan=self.reference_plan)
        

        
        self.history_messages.append({
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": self.system_message 
                },
            ]
        })
        
    def predict(self, obs: Dict=None) -> List:
        """
        Predict the next action(s) based on the current observation.
        """    
        
        assert len(self.observations) == len(self.actions) and len(self.actions) == len(self.thoughts) \
            , "The number of observations and actions should be the same."

        status = False
        context_trims = 0
        while not status:
            messages = self.history_messages.copy()
            messages.append({
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Observation: {}\n".format(str(obs))
                    }
                ]
            })  
            _t0_llm = time.perf_counter()
            try:
                call_model = self.model_call if self.model_call is not None else call_llm
                llm_payload = {
                    "model": self.model,
                    "provider": self.provider,
                    "base_url": self.base_url,
                    "api_key": self.api_key,
                    "messages": messages,
                    "max_tokens": self.max_tokens,
                    "top_p": self.top_p,
                    "temperature": self.temperature,
                }
                if self.max_tokens_param is not None:
                    llm_payload["max_tokens_param"] = self.max_tokens_param
                status, response = call_model(llm_payload)
            finally:
                self.t_llm_ms += (time.perf_counter() - _t0_llm) * 1000.0
                if self.model_call is None:
                    usage = get_last_llm_usage()
                    self.tokens_prompt += int(usage.get("prompt_tokens") or 0)
                    self.tokens_completion += int(usage.get("completion_tokens") or 0)
                    self.tokens_total += int(usage.get("total_tokens") or 0)
                    meta = get_last_llm_meta()
                    self.last_llm_meta = meta
                    self.llm_retries += int(meta.get("retries") or 0)
            response = (response or "").strip()
            if not status:
                if response == "context_length_exceeded":
                    if len(self.history_messages) <= 3 or context_trims >= 5:
                        raise ProviderInfraError(
                            "Context length exceeded and history cannot be trimmed further",
                            code="context_length_exceeded",
                        )
                    self.history_messages = [self.history_messages[0]] + self.history_messages[3:]
                    context_trims += 1
                else:
                    raise ProviderInfraError(
                        f"Failed to call LLM: {response}",
                        code=str(response),
                    )
            

        try:
            action = self.parse_action(response)
            thought = re.search(r'Thought:(.*?)Action', response, flags=re.DOTALL)
            if thought:
                thought = thought.group(1).strip()
            else:
                thought = response
        except ValueError as e:
            print("Failed to parse action from response", e)
            action = None
        
        logger.info("Observation: %s", obs)
        logger.info("Response: %s", response)

        self._add_message(obs, thought, action)
        self.observations.append(obs)
        self.thoughts.append(thought)
        self.responses.append(response)
        self.actions.append(action)

        # if action is not None:
        #     self.codes.append(action.code)
        # else:
        #     self.codes.append(None)

        return response, action
        
    
    def _add_message(self, observations: str, thought: str, action: Action):
        self.history_messages.append({
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "Observation: {}".format(observations)
                }
            ]
        })
        self.history_messages.append({
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": "Thought: {}\n\nAction: {}".format(thought, str(action))
                }
            ]
        })
        if len(self.history_messages) > self.max_memory_length*2+1:
            self.history_messages = [self.history_messages[0]] + self.history_messages[-self.max_memory_length*2:]
    
    def parse_action(self, output: str) -> Action:
        """ Parse action from text """
        if output is None or len(output) == 0:
            pass
        action_string = ""
        patterns = [r'["\']?Action["\']?:? (.*?)Observation',r'["\']?Action["\']?:? (.*?)Thought', r'["\']?Action["\']?:? (.*?)$', r'^(.*?)Observation']

        for p in patterns:
            match = re.search(p, output, flags=re.DOTALL)
            if match:
                action_string = match.group(1).strip()
                break
        if action_string == "":
            action_string = output.strip()
        
        output_action = None
        for action_cls in self._AVAILABLE_ACTION_CLASSES:
            action = action_cls.parse_action_from_text(action_string)
            if action is not None:
                output_action = action
                break
        if output_action is None:
            action_string = action_string.replace(r"\_", "_").replace("'''","```")
            for action_cls in self._AVAILABLE_ACTION_CLASSES:
                action = action_cls.parse_action_from_text(action_string)
                if action is not None:
                    output_action = action
                    break
        
        return output_action
    

    
    def run(self):
        assert self.env is not None, "Environment is not set."
        result = ""
        done = False
        step_idx = 0
        obs = "You are in the folder now."
        retry_count = 0
        last_action = None
        repeat_action = False
        while not done and step_idx < self.max_steps:

            _, action = self.predict(
                obs
            )
            if action is None:
                logger.info("Failed to parse action from response, try again.")
                retry_count += 1
                if retry_count > 3:
                    logger.info("Failed to parse action from response, stop.")
                    break
                obs = "Failed to parse action from your response, make sure you provide a valid action."
            else:
                logger.info("Step %d: %s", step_idx + 1, action)
                if last_action is not None and last_action == action:
                    if repeat_action:
                        self.export_syntax = detect_export_syntax(self.actions, result or "result.csv")
                        return False, "ERROR: Repeated action"
                    else:
                        obs = "The action is the same as the last one, you MUST provide a DIFFERENT SQL code or Python Code or different action. you MUST provide a DIFFERENT SQL code or Python Code or different action. you MUST provide a DIFFERENT SQL code or Python Code or different action."
                        repeat_action = True
                else:
                    is_db_or_container_action = isinstance(
                        action,
                        (
                            Bash,
                            LOCAL_DB_SQL,
                            BIGQUERY_EXEC_SQL,
                            SNOWFLAKE_EXEC_SQL,
                            BQ_GET_TABLES,
                            BQ_GET_TABLE_INFO,
                            BQ_SAMPLE_ROWS,
                        ),
                    )
                    _t0_db = time.perf_counter()
                    try:
                        obs, done = self.env.step(action)
                    finally:
                        if is_db_or_container_action:
                            self.t_db_ms += (time.perf_counter() - _t0_db) * 1000.0
                    last_action = action
                    repeat_action = False

            if done:
                if isinstance(action, Terminate):
                    result = action.output
                logger.info("The task is done.")
                break
            step_idx += 1

        self.export_syntax = detect_export_syntax(self.actions, result or "result.csv")
        return done, result

    def get_trajectory(self):
        trajectory = []
        for i in range(len(self.observations)):
            trajectory.append({
                "observation": self.observations[i],
                "thought": self.thoughts[i],
                "action": str(self.actions[i]),
                # "code": self.codes[i],
                "response": self.responses[i]
            })
        trajectory_log = {
            "Task": self.instruction,
            "system_message": self.system_message,
            "trajectory": trajectory
        }
        return trajectory_log


if __name__ == "__main__":
    agent = PromptAgent()
    response = """
BIGQUERY_EXEC_SQL(sql_query=\"\"\"
WITH purchase_users AS (
  SELECT DISTINCT user_pseudo_id
  FROM `bigquery-public-data.ga4_obfuscated_sample_ecommerce.events_*`
  WHERE event_name = 'purchase' AND _TABLE_SUFFIX BETWEEN '20201201' AND '20201231'
),
pageviews AS (
  SELECT user_pseudo_id, COUNT(*) AS pageviews
  FROM `bigquery-public-data.ga4_obfuscated_sample_ecommerce.events_*`
  WHERE event_name = 'page_view' AND _TABLE_SUFFIX BETWEEN '20201201' AND '20201231'
  GROUP BY user_pseudo_id
),
pageviews_by_user AS (
  SELECT 
    p.user_pseudo_id, 
    p.pageviews,
    CASE WHEN pu.user_pseudo_id IS NOT NULL THEN 'purchaser' ELSE 'non-purchaser' END AS user_type
  FROM pageviews p
  LEFT JOIN purchase_users pu ON p.user_pseudo_id = pu.user_pseudo_id
)
SELECT user_type, AVG(pageviews) AS avg_pageviews
FROM pageviews_by_user
GROUP BY user_type
\"\"\", is_save=True, save_path="avg_pageviews_dec_2020.csv")
"""

    response = """
BIGQUERY_EXEC_SQL(sql_query=\"\"\"
SELECT DISTINCT user_pseudo_id
FROM bigquery-public-data.ga4_obfuscated_sample_ecommerce.events_*
WHERE event_name = 'purchase' AND _TABLE_SUFFIX BETWEEN '20201201' AND '20201231'
\"\"\", is_save=False)
"""


    action = agent.parse_action(response)
    print(action)
