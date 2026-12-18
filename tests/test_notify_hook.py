"""Tests for NotificationHook: once-per-job webhook posting from Azure ML steps."""

import json
import logging
import os
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from kedro_azureml_pipeline.constants import (
    KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME,
    KEDRO_AZUREML_MLFLOW_NODE_NAME,
    KEDRO_AZUREML_NOTIFY,
    KEDRO_AZUREML_NOTIFY_OUTCOME,
    KEDRO_AZUREML_NOTIFY_SIBLINGS,
    KEDRO_AZUREML_NOTIFY_START,
)
from kedro_azureml_pipeline.hooks.notify import (
    SLACK_POST_MESSAGE_URL,
    THREAD_TAG,
    NotificationEvent,
    NotificationHook,
    SiblingOutcome,
    default_payload,
    studio_url,
)

WEBHOOK_VAR = "HOOK_URL"
WEBHOOK_URL = "https://hooks.example.test/services/secret-token"
TOKEN_VAR = "BOT_TOKEN"
TOKEN = "xoxb-secret-bot-token"
CHANNEL = "C0123456789"
ENV_VARS = [
    KEDRO_AZUREML_NOTIFY,
    KEDRO_AZUREML_NOTIFY_START,
    KEDRO_AZUREML_NOTIFY_OUTCOME,
    KEDRO_AZUREML_NOTIFY_SIBLINGS,
    KEDRO_AZUREML_MLFLOW_NODE_NAME,
    KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME,
    "MLFLOW_EXPERIMENT_NAME",
    "MLFLOW_RUN_ID",
    "KEDRO_ENV",
    "AZUREML_RUN_ID",
    "AZUREML_ROOT_RUN_ID",
    "AZUREML_ARM_SUBSCRIPTION",
    "AZUREML_ARM_RESOURCEGROUP",
    "AZUREML_ARM_WORKSPACE_NAME",
    WEBHOOK_VAR,
    TOKEN_VAR,
]
IDENTIFIERS = {
    "AZUREML_RUN_ID": "step-1",
    "AZUREML_ROOT_RUN_ID": "root-1",
    "AZUREML_ARM_SUBSCRIPTION": "sub",
    "AZUREML_ARM_RESOURCEGROUP": "rg",
    "AZUREML_ARM_WORKSPACE_NAME": "ws",
}


@pytest.fixture(autouse=True)
def clean_env():
    """Remove every variable the hook reads before and after each test."""
    saved = {k: os.environ.pop(k, None) for k in ENV_VARS}
    yield
    for k in ENV_VARS:
        os.environ.pop(k, None)
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v


def stamp(
    *,
    events=("start", "success", "failure"),
    payload=None,
    wait_timeout=60,
    start=False,
    poster=False,
    siblings="",
    api=False,
    webhook=True,
    group_failures=False,
):
    """Put the generator's stamped definition and markers into the environment.

    ``api=True`` names the Slack API transport and puts the token in the
    environment; ``webhook=False`` leaves the webhook out of the definition.
    """
    os.environ[KEDRO_AZUREML_NOTIFY] = json.dumps({
        "webhook_env": WEBHOOK_VAR if webhook else None,
        "token_env": TOKEN_VAR if api else None,
        "channel": CHANNEL if api else None,
        "events": list(events),
        "payload": payload,
        "wait_timeout": wait_timeout,
        "group_failures": group_failures,
        "job_name": "job-a",
        "display_name": "Job A",
        "pipeline_name": "training",
    })
    os.environ["KEDRO_ENV"] = "prod"
    os.environ[WEBHOOK_VAR] = WEBHOOK_URL
    if api:
        os.environ[TOKEN_VAR] = TOKEN
    os.environ.update(IDENTIFIERS)
    if start:
        os.environ[KEDRO_AZUREML_NOTIFY_START] = "1"
    if poster:
        os.environ[KEDRO_AZUREML_NOTIFY_OUTCOME] = "1"
        os.environ[KEDRO_AZUREML_NOTIFY_SIBLINGS] = siblings


@pytest.fixture
def hook():
    """A hook with a controllable clock and a no-op sleep."""
    h = NotificationHook()
    ticks = iter(range(0, 100_000, 10))
    h._clock = lambda: next(ticks)
    h._sleep = MagicMock()
    return h


class _Posts(list):
    """A list of posts with the attributes the ``urlopen`` fixture sets."""


@pytest.fixture
def urlopen():
    """Capture every post as ``(url, body, timeout)``; the response body is ``posts.reply``."""
    posts = _Posts()
    posts.reply = b"ok"
    posts.headers = []

    def fake(request, timeout):
        posts.append((request.full_url, json.loads(request.data.decode("utf-8")), timeout))
        posts.headers.append(dict(request.header_items()))
        response = MagicMock()
        response.__enter__.return_value.read.return_value = posts.reply
        return response

    with patch("kedro_azureml_pipeline.hooks.notify.urllib.request.urlopen", side_effect=fake):
        yield posts


@pytest.fixture
def slack(monkeypatch):
    """A fake ``mlflow`` module whose client stores tags per run, patched into the hook's imports."""
    tags: dict[str, dict[str, str]] = {}
    mock = MagicMock()
    client = mock.MlflowClient.return_value
    client.set_tag.side_effect = lambda run_id, key, value: tags.setdefault(run_id, {}).__setitem__(key, value)
    client.get_run.side_effect = lambda run_id: SimpleNamespace(data=SimpleNamespace(tags=dict(tags.get(run_id, {}))))
    monkeypatch.setitem(__import__("sys").modules, "mlflow", mock)
    mock.tags = tags
    return mock


def _run(name, status, tags=None):
    """A minimal MLflow run object as ``search_runs`` returns it."""
    return SimpleNamespace(
        data=SimpleNamespace(tags={"kedro.node_name": name, **(tags or {})}), info=SimpleNamespace(status=status)
    )


def fake_mlflow(search_results):
    """An ``mlflow`` module whose client returns *search_results* page by page, repeating the last."""
    mock = MagicMock()
    client = mock.MlflowClient.return_value
    client.get_experiment_by_name.return_value = SimpleNamespace(experiment_id="exp-1")
    calls = iter(search_results)
    last = search_results[-1]
    client.search_runs.side_effect = lambda *a, **k: next(calls, last)
    return mock


class TestInert:
    """Without a stamped definition the hook does nothing."""

    def test_no_definition_posts_nothing(self, hook, urlopen):
        os.environ[KEDRO_AZUREML_NOTIFY_START] = "1"
        os.environ[KEDRO_AZUREML_NOTIFY_OUTCOME] = "1"
        hook.before_pipeline_run()
        hook.on_pipeline_error(RuntimeError("boom"))
        hook.after_pipeline_run()
        assert urlopen == []


class TestStart:
    """``start`` is posted once, by the announcer only."""

    def test_announcer_posts_start(self, hook, urlopen):
        stamp(start=True)
        hook.before_pipeline_run()
        assert len(urlopen) == 1
        url, body, timeout = urlopen[0]
        assert url == WEBHOOK_URL
        assert timeout == 10
        assert body["text"].startswith("[start] Job A (pipeline training, env prod) started.")
        assert (
            "https://ml.azure.com/runs/root-1?wsid=/subscriptions/sub/resourcegroups/rg/workspaces/ws" in body["text"]
        )

    def test_non_announcer_posts_nothing(self, hook, urlopen):
        stamp(start=False)
        hook.before_pipeline_run()
        assert urlopen == []

    def test_start_disabled_posts_nothing(self, hook, urlopen):
        stamp(events=["failure"], start=True)
        hook.before_pipeline_run()
        assert urlopen == []


class TestFailure:
    """``failure`` is posted by the step that raised."""

    def test_failure_names_node_and_error_head(self, hook, urlopen):
        stamp()
        os.environ[KEDRO_AZUREML_MLFLOW_NODE_NAME] = "tune_model"
        hook.before_pipeline_run()
        hook.on_pipeline_error(RuntimeError("x" * 300))
        assert len(urlopen) == 1
        text = urlopen[0][1]["text"]
        assert text.startswith("[failure] Job A (pipeline training, env prod) failed in node tune_model after ")
        assert "x" * 250 in text
        assert "x" * 251 not in text

    def test_failure_disabled_posts_nothing(self, hook, urlopen):
        stamp(events=["start", "success"])
        hook.on_pipeline_error(RuntimeError("boom"))
        assert urlopen == []

    def test_failure_without_node_name(self, hook, urlopen):
        stamp(events=["failure"])
        hook.on_pipeline_error(RuntimeError("boom"))
        assert "failed in node None" in urlopen[0][1]["text"]


class TestOutcome:
    """The poster posts the outcome once, after its siblings."""

    def test_non_poster_posts_nothing(self, hook, urlopen):
        stamp(poster=False)
        hook.before_pipeline_run()
        hook.after_pipeline_run()
        assert urlopen == []

    def test_outcome_events_disabled_posts_nothing(self, hook, urlopen):
        stamp(events=["start"], poster=True)
        hook.after_pipeline_run()
        assert urlopen == []

    def test_no_siblings_posts_success_immediately(self, hook, urlopen):
        stamp(poster=True)
        hook.before_pipeline_run()
        with patch.dict("sys.modules", {"mlflow": MagicMock()}) as modules:
            hook.after_pipeline_run()
            modules["mlflow"].MlflowClient.assert_not_called()
        assert len(urlopen) == 1
        assert urlopen[0][1]["text"].startswith("[success] Job A (pipeline training, env prod) finished after 10s.")

    def test_success_disabled_but_failure_enabled_posts_nothing_on_success(self, hook, urlopen):
        stamp(events=["failure"], poster=True)
        hook.after_pipeline_run()
        assert urlopen == []

    def test_waits_for_two_siblings_then_posts_once(self, hook, urlopen):
        stamp(poster=True, siblings="leaf_a,leaf_b")
        os.environ["MLFLOW_EXPERIMENT_NAME"] = "exp"
        mlflow = fake_mlflow([
            [],
            [_run("leaf_a", "RUNNING")],
            [_run("leaf_a", "FINISHED"), _run("leaf_b", "RUNNING")],
            [_run("leaf_a", "FINISHED"), _run("leaf_b", "FINISHED")],
        ])
        with patch.dict("sys.modules", {"mlflow": mlflow}):
            hook.after_pipeline_run()
        assert hook._sleep.call_count == 3
        client = mlflow.MlflowClient.return_value
        client.get_experiment_by_name.assert_called_once_with("exp")
        client.search_runs.assert_called_with(["exp-1"], filter_string="tags.mlflow.rootRunId = 'root-1'")
        assert len(urlopen) == 1
        assert urlopen[0][1]["text"].startswith("[success]")

    def test_experiment_name_falls_back_to_generator_variable(self, hook, urlopen):
        stamp(poster=True, siblings="leaf_a")
        os.environ[KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME] = "exp-from-generator"
        mlflow = fake_mlflow([[_run("leaf_a", "FINISHED")]])
        with patch.dict("sys.modules", {"mlflow": mlflow}):
            hook.after_pipeline_run()
        mlflow.MlflowClient.return_value.get_experiment_by_name.assert_called_once_with("exp-from-generator")
        assert len(urlopen) == 1

    def test_failed_sibling_with_error_tag_posts_nothing(self, hook, urlopen):
        stamp(poster=True, siblings="leaf_a")
        os.environ["MLFLOW_EXPERIMENT_NAME"] = "exp"
        mlflow = fake_mlflow([[_run("leaf_a", "FAILED", {"kedro.error": "boom"})]])
        with patch.dict("sys.modules", {"mlflow": mlflow}):
            hook.after_pipeline_run()
        assert urlopen == []

    @pytest.mark.parametrize("status", ["FAILED", "KILLED"])
    def test_sibling_ended_without_error_tag_posts_failure_summary(self, hook, urlopen, status):
        stamp(poster=True, siblings="leaf_a,leaf_b")
        os.environ["MLFLOW_EXPERIMENT_NAME"] = "exp"
        mlflow = fake_mlflow([[_run("leaf_a", status), _run("leaf_b", "FINISHED")]])
        with patch.dict("sys.modules", {"mlflow": mlflow}):
            hook.after_pipeline_run()
        assert len(urlopen) == 1
        text = urlopen[0][1]["text"]
        assert text.startswith("[failure] Job A (pipeline training, env prod) failed in node leaf_a")
        assert "step ended without reporting (killed or cancelled)" in text

    def test_unreported_sibling_with_failure_disabled_posts_nothing(self, hook, urlopen):
        stamp(events=["success"], poster=True, siblings="leaf_a")
        os.environ["MLFLOW_EXPERIMENT_NAME"] = "exp"
        mlflow = fake_mlflow([[_run("leaf_a", "KILLED")]])
        with patch.dict("sys.modules", {"mlflow": mlflow}):
            hook.after_pipeline_run()
        assert urlopen == []

    def test_wait_cap_posts_outcome_unknown_naming_pending(self, hook, urlopen, caplog):
        stamp(poster=True, siblings="leaf_a,leaf_b", wait_timeout=25)
        os.environ["MLFLOW_EXPERIMENT_NAME"] = "exp"
        mlflow = fake_mlflow([[_run("leaf_b", "FINISHED")]])
        with patch.dict("sys.modules", {"mlflow": mlflow}), caplog.at_level(logging.WARNING):
            hook.after_pipeline_run()
        assert len(urlopen) == 1
        text = urlopen[0][1]["text"]
        assert text.startswith("[unknown] Job A (pipeline training, env prod): outcome unknown")
        assert "Still pending: leaf_a" in text
        assert "gave up waiting for sibling steps ['leaf_a']" in caplog.text

    def test_missing_experiment_counts_as_pending(self, hook, urlopen):
        stamp(poster=True, siblings="leaf_a", wait_timeout=15)
        mlflow = fake_mlflow([[_run("leaf_a", "FINISHED")]])
        with patch.dict("sys.modules", {"mlflow": mlflow}):
            hook.after_pipeline_run()
        mlflow.MlflowClient.return_value.search_runs.assert_not_called()
        assert urlopen[0][1]["text"].startswith("[unknown]")

    def test_mlflow_not_installed_posts_success_with_warning(self, hook, urlopen, caplog):
        stamp(poster=True, siblings="leaf_a")
        with patch.dict("sys.modules", {"mlflow": None}), caplog.at_level(logging.WARNING):
            hook.after_pipeline_run()
        assert "mlflow is not installed" in caplog.text
        assert urlopen[0][1]["text"].startswith("[success]")


class TestPosting:
    """The post never raises and never logs the URL."""

    def test_http_error_is_logged_without_url(self, hook, caplog):
        stamp(start=True)
        with (
            patch("kedro_azureml_pipeline.hooks.notify.urllib.request.urlopen", side_effect=TimeoutError("slow")),
            caplog.at_level(logging.WARNING),
        ):
            hook.before_pipeline_run()
        assert "posting the 'start' notification failed: TimeoutError" in caplog.text
        assert "secret-token" not in caplog.text

    def test_unset_webhook_variable_logs_and_skips(self, hook, urlopen, caplog):
        stamp(start=True)
        del os.environ[WEBHOOK_VAR]
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert urlopen == []
        assert f"{WEBHOOK_VAR} is unset" in caplog.text

    def test_non_http_url_is_refused(self, hook, urlopen, caplog):
        stamp(start=True)
        os.environ[WEBHOOK_VAR] = "file:///etc/passwd"
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert urlopen == []
        assert "is not an http(s) URL" in caplog.text

    def test_success_is_logged_at_info(self, hook, urlopen, caplog):
        stamp(start=True)
        with caplog.at_level(logging.INFO):
            hook.before_pipeline_run()
        assert "posted the 'start' notification for job job-a" in caplog.text
        assert "secret-token" not in caplog.text


class TestSlackApi:
    """The Slack API transport: bearer posts, a thread per run, webhook fallback."""

    def test_start_posts_to_chat_post_message_with_bearer_token(self, hook, urlopen, slack):
        stamp(start=True, api=True)
        urlopen.reply = b'{"ok": true, "ts": "1700000000.000100"}'
        hook.before_pipeline_run()
        (url, body, timeout) = urlopen[0]
        headers = urlopen.headers[0]
        assert url == SLACK_POST_MESSAGE_URL
        assert body["channel"] == CHANNEL
        assert body["text"].startswith("[start] Job A")
        assert "thread_ts" not in body
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        assert timeout == 10

    def test_start_records_the_thread_on_the_root_run(self, hook, urlopen, slack):
        stamp(start=True, api=True)
        urlopen.reply = b'{"ok": true, "ts": "1700000000.000100"}'
        hook.before_pipeline_run()
        assert slack.tags == {"root-1": {THREAD_TAG: "1700000000.000100"}}

    def test_outcome_replies_in_the_thread_and_broadcasts(self, hook, urlopen, slack):
        stamp(poster=True, api=True)
        slack.tags["root-1"] = {THREAD_TAG: "1700000000.000100"}
        urlopen.reply = b'{"ok": true, "ts": "1700000000.000200"}'
        hook.before_pipeline_run()
        hook.after_pipeline_run()
        (_, body, _) = urlopen[-1]
        assert body["thread_ts"] == "1700000000.000100"
        assert body["reply_broadcast"] is True
        assert body["text"].startswith("[success] Job A")
        assert slack.tags["root-1"] == {THREAD_TAG: "1700000000.000100"}, "outcomes never rewrite the thread"

    def test_failure_replies_in_the_thread(self, hook, urlopen, slack):
        stamp(api=True)
        slack.tags["root-1"] = {THREAD_TAG: "1700000000.000100"}
        urlopen.reply = b'{"ok": true}'
        hook.before_pipeline_run()
        hook.on_pipeline_error(RuntimeError("boom"))
        assert urlopen[-1][1]["thread_ts"] == "1700000000.000100"

    def test_outcome_without_a_thread_posts_plainly(self, hook, urlopen, slack):
        stamp(poster=True, api=True)
        urlopen.reply = b'{"ok": true}'
        hook.before_pipeline_run()
        hook.after_pipeline_run()
        assert "thread_ts" not in urlopen[-1][1]

    def test_unreadable_thread_posts_plainly_with_warning(self, hook, urlopen, slack, caplog):
        stamp(poster=True, api=True)
        slack.MlflowClient.return_value.get_run.side_effect = ConnectionError("down")
        urlopen.reply = b'{"ok": true}'
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
            hook.after_pipeline_run()
        assert "thread_ts" not in urlopen[-1][1]
        assert "could not read the notification thread: ConnectionError" in caplog.text

    def test_thread_lookup_needs_a_root_run_id(self, hook, urlopen, slack):
        stamp(poster=True, api=True)
        del os.environ["AZUREML_ROOT_RUN_ID"]
        urlopen.reply = b'{"ok": true}'
        hook.before_pipeline_run()
        hook.after_pipeline_run()
        slack.MlflowClient.return_value.get_run.assert_not_called()

    def test_recording_the_thread_needs_a_root_run_id(self, hook, urlopen, slack):
        stamp(start=True, api=True)
        del os.environ["AZUREML_ROOT_RUN_ID"]
        urlopen.reply = b'{"ok": true, "ts": "1"}'
        hook.before_pipeline_run()
        assert slack.tags == {}

    def test_start_without_a_timestamp_records_nothing(self, hook, urlopen, slack):
        stamp(start=True, api=True)
        urlopen.reply = b'{"ok": true}'
        hook.before_pipeline_run()
        assert slack.tags == {}

    def test_unrecordable_thread_is_logged(self, hook, urlopen, slack, caplog):
        stamp(start=True, api=True)
        slack.MlflowClient.return_value.set_tag.side_effect = ConnectionError("down")
        urlopen.reply = b'{"ok": true, "ts": "1"}'
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert "could not record the notification thread: ConnectionError" in caplog.text

    def test_mlflow_not_installed_posts_without_a_thread(self, hook, urlopen, monkeypatch, caplog):
        stamp(start=True, api=True)
        monkeypatch.setitem(__import__("sys").modules, "mlflow", None)
        urlopen.reply = b'{"ok": true, "ts": "1"}'
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert len(urlopen) == 1
        assert "could not record the notification thread: ModuleNotFoundError" in caplog.text

    def test_refusal_is_logged_with_slack_error(self, hook, urlopen, slack, caplog):
        stamp(start=True, api=True)
        urlopen.reply = b'{"ok": false, "error": "not_in_channel"}'
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert "Slack refused the 'start' notification: not_in_channel" in caplog.text
        assert slack.tags == {}
        assert TOKEN not in caplog.text

    @pytest.mark.parametrize("reply", [b"not json", b"[1, 2]"])
    def test_non_object_reply_counts_as_refused(self, hook, urlopen, slack, caplog, reply):
        stamp(start=True, api=True)
        urlopen.reply = reply
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert "Slack refused the 'start' notification: None" in caplog.text

    def test_transport_error_is_logged_without_token(self, hook, slack, caplog):
        stamp(start=True, api=True)
        with (
            patch("kedro_azureml_pipeline.hooks.notify.urllib.request.urlopen", side_effect=TimeoutError("slow")),
            caplog.at_level(logging.WARNING),
        ):
            hook.before_pipeline_run()
        assert "posting the 'start' notification failed: TimeoutError" in caplog.text
        assert TOKEN not in caplog.text

    def test_missing_token_falls_back_to_the_webhook(self, hook, urlopen, slack):
        stamp(start=True, api=True)
        del os.environ[TOKEN_VAR]
        hook.before_pipeline_run()
        assert urlopen[0][0] == WEBHOOK_URL
        assert "channel" not in urlopen[0][1]

    def test_missing_token_and_no_webhook_names_the_token_variable(self, hook, urlopen, slack, caplog):
        stamp(start=True, api=True, webhook=False)
        del os.environ[TOKEN_VAR]
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert urlopen == []
        assert f"{TOKEN_VAR} is unset" in caplog.text

    def test_custom_builder_payload_is_sent_with_the_channel(self, hook, urlopen, slack):
        stamp(start=True, api=True, payload=f"{__name__}:build_blocks")
        urlopen.reply = b'{"ok": true}'
        hook.before_pipeline_run()
        body = urlopen[0][1]
        assert body["channel"] == CHANNEL
        assert body["blocks"][0]["text"]["text"] == "start Job A"


def build_blocks(event):
    """Payload builder returning Slack blocks."""
    return {"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": f"{event.event} {event.display_name}"}}]}


def build_broken(event):
    """Payload builder that raises."""
    raise ValueError(f"cannot render {event.event}")


def build_not_mapping(event):
    """Payload builder returning the wrong type."""
    return [event.event]


class TestPayloadBuilder:
    """Custom payload builders and the default fallback."""

    def test_custom_builder_mapping_is_posted_unchanged(self, hook, urlopen):
        stamp(start=True, payload="tests.test_notify_hook:build_blocks")
        hook.before_pipeline_run()
        assert urlopen[0][1] == build_blocks(NotificationEvent("start", "job-a", "Job A", "training", "prod"))

    def test_builder_receives_full_event(self, hook, urlopen):
        seen = []
        stamp(events=["failure"], payload="tests.test_notify_hook:build_blocks")
        os.environ[KEDRO_AZUREML_MLFLOW_NODE_NAME] = "fit_model"
        hook.before_pipeline_run()
        with patch("tests.test_notify_hook.build_blocks", side_effect=lambda e: seen.append(e) or {"text": "x"}):
            hook.on_pipeline_error(RuntimeError("boom"))
        event = seen[0]
        assert event.event == "failure"
        assert event.node == "fit_model"
        assert (event.error, event.error_type) == ("boom", "RuntimeError")
        assert event.root_run_id == "root-1"
        assert event.environment == IDENTIFIERS
        assert event.elapsed_seconds == 10

    def test_raising_builder_falls_back_to_default(self, hook, urlopen, caplog):
        stamp(start=True, payload="tests.test_notify_hook:build_broken")
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert "payload builder tests.test_notify_hook:build_broken failed (cannot render start)" in caplog.text
        assert urlopen[0][1]["text"].startswith("[start]")

    def test_non_mapping_builder_falls_back_to_default(self, hook, urlopen, caplog):
        stamp(start=True, payload="tests.test_notify_hook:build_not_mapping")
        with caplog.at_level(logging.WARNING):
            hook.before_pipeline_run()
        assert "returned list, not a mapping" in caplog.text
        assert urlopen[0][1]["text"].startswith("[start]")


class TestHelpers:
    """Studio URL and default payload rendering."""

    def test_studio_url_requires_every_identifier(self):
        assert studio_url(IDENTIFIERS) == (
            "https://ml.azure.com/runs/root-1?wsid=/subscriptions/sub/resourcegroups/rg/workspaces/ws"
        )
        partial = dict(IDENTIFIERS)
        del partial["AZUREML_ARM_WORKSPACE_NAME"]
        assert studio_url(partial) is None

    def test_default_payload_without_link_or_elapsed(self):
        event = NotificationEvent("success", "job-a", "Job A", "training", "prod")
        assert default_payload(event) == {"text": "[success] Job A (pipeline training, env prod) finished."}

    def test_default_payload_uses_root_run_id_when_no_studio_url(self):
        event = NotificationEvent("start", "job-a", "Job A", "training", "prod", root_run_id="root-9")
        assert default_payload(event)["text"].endswith("started. Run: root-9")

    def test_default_payload_renders_a_failure_reminder(self):
        event = NotificationEvent(
            "failure",
            "job-a",
            "Job A",
            "training",
            "prod",
            node="predict",
            error="boom",
            reminder=True,
            failing_since="2026-12-12T16:00:00+00:00",
        )
        assert default_payload(event) == {
            "text": "[failure] reminder: Job A (pipeline training, env prod) still fails in node predict "
            "since 2026-12-12T16:00:00+00:00: boom"
        }

    def test_default_payload_renders_resolved(self):
        event = NotificationEvent(
            "resolved",
            "job-a",
            "Job A",
            "training",
            "prod",
            node="predict",
            error_type="ValueError",
            failing_since="2026-12-12T16:00:00+00:00",
        )
        assert default_payload(event) == {
            "text": "[resolved] Job A (pipeline training, env prod) no longer fails in node predict "
            "(ValueError, since 2026-12-12T16:00:00+00:00)."
        }

    def test_sibling_outcome_defaults(self):
        assert SiblingOutcome(finished=True) == SiblingOutcome(True, (), (), ())


from kedro_azureml_pipeline.hooks.notify import (  # noqa: E402
    DEGRADED_SINCE_TAG,
    FAILING_SINCE_TAG,
    FAILURE_JOB_TAG,
    FAILURE_LAST_POST_TAG,
    FAILURE_SIGNATURE_TAG,
    FAILURE_STATE_TAG,
    FAILURE_THREAD_TAG,
    JOB_NAME_TAG,
    LAST_POST_TAG,
    OUTAGE_THREAD_TAG,
    PREVIOUS_RUNS_SCANNED,
    ROOT_RUN_TAG,
    STATE_TAG,
    WARNING_TABLES_TAG,
    decide_failure,
    decide_outage,
    warning_tables,
)

HOUR_MS = 3_600_000
REPEAT = {"repeat_ms": 24 * HOUR_MS, "tolerance_ms": 15 * 60_000}
EMPTY = "actual_system_conditions:empty:2026-09-30T08:55:00+00:00"
STALE = "actual_gas_price:stale:2026-10-01T00:00:00+00:00"


def _degraded(since=0, last_post=0, tables="actual_system_conditions", thread="100.1"):
    return {
        STATE_TAG: "degraded",
        DEGRADED_SINCE_TAG: str(since),
        LAST_POST_TAG: str(last_post),
        WARNING_TABLES_TAG: tables,
        OUTAGE_THREAD_TAG: thread,
    }


class TestDecideOutage:
    """Every cell of the decision table, on run start times."""

    def test_a_clean_run_with_no_history_posts_nothing(self):
        decision = decide_outage(None, (), 0, **REPEAT)
        assert (decision.post, decision.state) == (None, {STATE_TAG: "clean"})

    def test_the_first_degraded_run_warns_and_starts_the_outage(self):
        decision = decide_outage({STATE_TAG: "clean"}, (EMPTY,), 9 * HOUR_MS, **REPEAT)
        assert (decision.post, decision.reminder, decision.thread) == ("warning", False, None)
        assert decision.state[DEGRADED_SINCE_TAG] == str(9 * HOUR_MS)
        assert decision.state[WARNING_TABLES_TAG] == "actual_system_conditions"

    def test_a_degraded_run_within_the_interval_posts_nothing(self):
        decision = decide_outage(_degraded(), (EMPTY,), 5 * HOUR_MS, **REPEAT)
        assert decision.post is None
        assert decision.state[LAST_POST_TAG] == "0"
        assert decision.state[OUTAGE_THREAD_TAG] == "100.1"

    def test_a_run_slightly_early_inside_the_tolerance_reminds(self):
        decision = decide_outage(_degraded(), (EMPTY,), 24 * HOUR_MS - 2 * 60_000, **REPEAT)
        assert (decision.post, decision.reminder, decision.thread) == ("warning", True, "100.1")
        assert decision.state[LAST_POST_TAG] == str(24 * HOUR_MS - 2 * 60_000)

    def test_a_table_new_to_the_outage_warns_at_once(self):
        decision = decide_outage(_degraded(), (EMPTY, STALE), 4 * HOUR_MS, **REPEAT)
        assert (decision.post, decision.reminder) == ("warning", False)
        assert decision.state[WARNING_TABLES_TAG] == "actual_gas_price,actual_system_conditions"

    def test_a_flapping_table_does_not_warn_again(self):
        previous = _degraded(tables="actual_gas_price,actual_system_conditions")
        assert decide_outage(previous, (EMPTY, STALE), 6 * HOUR_MS, **REPEAT).post is None

    def test_a_clean_run_after_an_outage_recovers_in_its_thread(self):
        decision = decide_outage(_degraded(since=7), (), 30 * HOUR_MS, **REPEAT)
        assert (decision.post, decision.thread) == ("recovered", "100.1")
        assert decision.state == {STATE_TAG: "clean", DEGRADED_SINCE_TAG: "7"}

    def test_an_outage_without_a_thread_keeps_none(self):
        decision = decide_outage(_degraded(thread=""), (EMPTY,), 25 * HOUR_MS, **REPEAT)
        assert (decision.post, decision.thread) == ("warning", None)
        assert OUTAGE_THREAD_TAG not in decision.state

    def test_a_missing_start_has_no_instant(self):
        from kedro_azureml_pipeline.hooks.notify import _iso_from_ms

        assert _iso_from_ms(None) is None
        assert _iso_from_ms("") is None

    def test_tables_are_read_from_entries(self):
        assert warning_tables((EMPTY, STALE, EMPTY, ":broken")) == ("actual_gas_price", "actual_system_conditions")


def mlflow_store(*, fail=None):
    """An ``mlflow`` module whose client keeps root and step runs and their tags.

    ``add`` registers a run; a step run carries ``mlflow.rootRunId``. A search filters on
    its single ``tags.<key> = '<value>'`` condition, newest start first when ordered, and
    honours ``max_results``. ``fail`` makes a search whose filter contains it, ``set_tag``
    or ``get_run`` raise.
    """
    mock = MagicMock()
    client = mock.MlflowClient.return_value
    client.get_experiment_by_name.return_value = SimpleNamespace(experiment_id="exp-1")
    runs: dict[str, SimpleNamespace] = {}
    tags: dict[str, dict[str, str]] = {}

    def add(run_id, run_tags=None, *, start=0, root=None, status="FINISHED"):
        stored = tags.setdefault(run_id, {})
        stored.update(run_tags or {})
        if root:
            stored[ROOT_RUN_TAG] = root
        runs.setdefault(
            run_id,
            SimpleNamespace(data=SimpleNamespace(tags=stored), info=SimpleNamespace(run_id=run_id, start_time=start)),
        ).info.status = status

    def search(_ids, filter_string="", order_by=None, max_results=None):
        if fail and fail in filter_string:
            raise RuntimeError("search refused")
        key, value = re.fullmatch(r"tags\.(\S+) = '(.*)'", filter_string).groups()
        found = [run for run in runs.values() if run.data.tags.get(key) == value]
        if order_by:
            found.sort(key=lambda run: run.info.start_time, reverse=True)
        return found[:max_results] if max_results else found

    def get_run(run_id):
        if fail == "get_run":
            raise RuntimeError("run unreadable")
        return runs[run_id]

    def set_tag(run_id, key, value):
        if fail == "set_tag":
            raise RuntimeError("tag refused")
        tags.setdefault(run_id, {})[key] = value

    client.search_runs.side_effect = search
    client.get_run.side_effect = get_run
    client.set_tag.side_effect = set_tag
    mock.add = add
    mock.tags = tags
    return mock


def outage_mlflow(steps, previous=None, *, start=48 * HOUR_MS, fail=None):
    """A store holding the current run ``root-1`` with step runs tagged *steps*, and the job's *previous* root runs."""
    store = mlflow_store(fail=fail)
    store.add("root-1", start=start)
    for index, tags in enumerate(steps):
        store.add(f"step-{index}", tags, root="root-1")
    for run_id, tags in (previous or {}).items():
        store.add(run_id, {JOB_NAME_TAG: "job-a", **tags})
    return store


def _step(name, warning=None):
    return {"kedro.node_name": name, **({"kedro.warning": warning} if warning else {})}


OUTAGE_EVENTS = ("failure", "warning", "recovered")


class TestOutageReporting:
    """The poster reports degraded runs from every step and keeps the outage state."""

    def _run(self, hook, mlflow, **stamp_kwargs):
        stamp(events=stamp_kwargs.pop("events", OUTAGE_EVENTS), poster=True, **stamp_kwargs)
        os.environ["MLFLOW_EXPERIMENT_NAME"] = "exp"
        with patch.dict("sys.modules", {"mlflow": mlflow}):
            hook.after_pipeline_run()

    def test_a_warning_on_a_non_leaf_step_starts_an_outage_thread(self, hook, urlopen):
        urlopen.reply = b'{"ok": true, "ts": "200.5"}'
        mlflow = outage_mlflow([_step("prepare", EMPTY), _step("prune")])
        self._run(hook, mlflow, api=True)

        (_, body, _) = urlopen[0]
        assert body["text"].startswith("[warning] Job A")
        assert "actual_system_conditions:empty" in body["text"]
        assert "thread_ts" not in body
        assert mlflow.tags["root-1"][OUTAGE_THREAD_TAG] == "200.5"
        assert mlflow.tags["root-1"][JOB_NAME_TAG] == "job-a"
        assert mlflow.tags["root-1"][STATE_TAG] == "degraded"

    def test_a_reminder_replies_in_the_outage_thread(self, hook, urlopen):
        urlopen.reply = b'{"ok": true, "ts": "300.1"}'
        previous = {"root-1": {STATE_TAG: "clean"}, "root-0": _degraded(since=0, thread="200.5")}
        self._run(hook, outage_mlflow([_step("prepare", EMPTY)], previous, start=24 * HOUR_MS), api=True)

        (_, body, _) = urlopen[0]
        assert body["text"].startswith("[warning] reminder: Job A")
        assert (body["thread_ts"], body["reply_broadcast"]) == ("200.5", True)

    def test_recovery_replies_in_the_outage_thread(self, hook, urlopen):
        urlopen.reply = b'{"ok": true, "ts": "400.1"}'
        previous = {"root-0": _degraded(since=0, thread="200.5")}
        mlflow = outage_mlflow([_step("prepare"), _step("prune")], previous)
        self._run(hook, mlflow, api=True)

        (_, body, _) = urlopen[0]
        assert body["text"].startswith(
            "[recovered] Job A (pipeline training, env prod) is no longer degraded (since 1970-01-01T00:00:00+00:00)"
        )
        assert body["thread_ts"] == "200.5"
        assert mlflow.tags["root-1"][STATE_TAG] == "clean"

    def test_a_quiet_degraded_run_posts_nothing_and_keeps_the_state(self, hook, urlopen):
        previous = {"root-0": _degraded(since=0)}
        mlflow = outage_mlflow([_step("prepare", EMPTY)], previous, start=2 * HOUR_MS)
        self._run(hook, mlflow)

        assert urlopen == []
        assert mlflow.tags["root-1"][LAST_POST_TAG] == "0"

    def test_the_webhook_posts_a_separate_message(self, hook, urlopen):
        previous = {"root-0": _degraded(since=0, thread="200.5")}
        self._run(hook, outage_mlflow([_step("prepare", EMPTY)], previous, start=25 * HOUR_MS))

        (url, body, _) = urlopen[0]
        assert url == WEBHOOK_URL
        assert body["text"].startswith("[warning] reminder:")

    def test_a_degraded_run_posts_a_warning_instead_of_success(self, hook, urlopen):
        self._run(hook, outage_mlflow([_step("prepare", EMPTY)]), events=("success", "warning"))

        assert [body["text"].split()[0] for _, body, _ in urlopen] == ["[warning]"]

    def test_a_clean_run_still_posts_success(self, hook, urlopen):
        self._run(hook, outage_mlflow([_step("prepare")]), events=("success", "warning"))

        assert [body["text"].split()[0] for _, body, _ in urlopen] == ["[success]"]

    def test_an_unsubscribed_event_is_not_posted_but_the_state_is_kept(self, hook, urlopen):
        mlflow = outage_mlflow([_step("prepare", EMPTY)])
        self._run(hook, mlflow, events=("failure", "recovered"))

        assert urlopen == []
        assert mlflow.tags["root-1"][STATE_TAG] == "degraded"

    def test_a_previous_run_lookup_error_counts_as_no_history(self, hook, urlopen, caplog):
        self._run(hook, outage_mlflow([_step("prepare", EMPTY)], fail=JOB_NAME_TAG))

        assert urlopen[0][1]["text"].startswith("[warning] Job A")
        assert "could not read the job's previous run" in caplog.text

    def test_unreadable_degraded_marks_report_nothing(self, hook, urlopen, caplog):
        self._run(hook, outage_mlflow([], fail="mlflow.rootRunId"))

        assert urlopen == []
        assert "could not read the job's degraded marks" in caplog.text

    def test_an_unrecordable_state_is_logged(self, hook, urlopen, caplog):
        self._run(hook, outage_mlflow([_step("prepare", EMPTY)], fail="set_tag"))

        assert urlopen[0][1]["text"].startswith("[warning]")
        assert "could not record" in caplog.text

    def test_no_root_run_reports_nothing(self, hook, urlopen, caplog):
        stamp(events=OUTAGE_EVENTS, poster=True)
        os.environ.pop("AZUREML_ROOT_RUN_ID")
        os.environ["MLFLOW_EXPERIMENT_NAME"] = "exp"
        with patch.dict("sys.modules", {"mlflow": outage_mlflow([_step("prepare", EMPTY)])}):
            hook.after_pipeline_run()

        assert urlopen == []
        assert "not reading the job's outage state" in caplog.text

    def test_mlflow_not_installed_reports_nothing(self, hook, urlopen, monkeypatch, caplog):
        stamp(events=OUTAGE_EVENTS, poster=True)
        monkeypatch.setitem(__import__("sys").modules, "mlflow", None)
        hook.after_pipeline_run()

        assert urlopen == []
        assert "not reading the job's outage state" in caplog.text


T0 = int(datetime(2026, 12, 12, 16, tzinfo=UTC).timestamp() * 1000)
MINUTE_MS = 60_000
SIGNATURE = "observe_and_predict|ValueError"


def _open(since=T0, last_post=T0, thread="500.1"):
    outage = {FAILURE_SIGNATURE_TAG: SIGNATURE, FAILING_SINCE_TAG: str(since), FAILURE_LAST_POST_TAG: str(last_post)}
    if thread:
        outage[FAILURE_THREAD_TAG] = thread
    return {SIGNATURE: outage}


class TestDecideFailure:
    """Every cell of the failure decision table, on run start times."""

    def test_a_failure_with_no_open_outage_starts_one(self):
        decision = decide_failure({}, SIGNATURE, T0, **REPEAT)
        assert (decision.post, decision.reminder, decision.thread) == ("failure", False, None)
        assert decision.state == {
            FAILURE_SIGNATURE_TAG: SIGNATURE,
            FAILING_SINCE_TAG: str(T0),
            FAILURE_LAST_POST_TAG: str(T0),
        }

    def test_another_signature_starts_a_new_outage_and_drops_the_old(self):
        signature = "prepare_observation_data|ValueError"
        decision = decide_failure(_open(), signature, T0 + HOUR_MS, **REPEAT)
        assert (decision.post, decision.thread) == ("failure", None)
        assert decision.state[FAILURE_SIGNATURE_TAG] == signature
        assert decision.state[FAILING_SINCE_TAG] == str(T0 + HOUR_MS)

    def test_the_same_failure_within_the_interval_posts_nothing_and_carries_the_outage(self):
        decision = decide_failure(_open(), SIGNATURE, T0 + 23 * HOUR_MS, **REPEAT)
        assert decision.post is None
        assert decision.state == {
            FAILURE_SIGNATURE_TAG: SIGNATURE,
            FAILING_SINCE_TAG: str(T0),
            FAILURE_LAST_POST_TAG: str(T0),
            FAILURE_THREAD_TAG: "500.1",
        }

    def test_a_reminder_comes_inside_the_tolerance(self):
        decision = decide_failure(_open(), SIGNATURE, T0 + 24 * HOUR_MS - 10 * MINUTE_MS, **REPEAT)
        assert (decision.post, decision.reminder, decision.thread) == ("failure", True, "500.1")
        assert decision.state[FAILURE_LAST_POST_TAG] == str(T0 + 24 * HOUR_MS - 10 * MINUTE_MS)
        assert decision.state[FAILING_SINCE_TAG] == str(T0)

    def test_the_reminder_starts_at_the_tolerance_edge(self):
        edge = T0 + 24 * HOUR_MS - 15 * MINUTE_MS
        assert decide_failure(_open(), SIGNATURE, edge - 1, **REPEAT).post is None
        assert decide_failure(_open(), SIGNATURE, edge, **REPEAT).reminder is True

    def test_a_never_announced_outage_posts_a_first_message(self):
        decision = decide_failure(_open(last_post=0, thread=""), SIGNATURE, T0 + HOUR_MS, **REPEAT)
        assert (decision.post, decision.reminder, decision.thread) == ("failure", False, None)
        assert decision.state[FAILING_SINCE_TAG] == str(T0)

    def test_the_next_reminder_counts_from_the_last_reminder(self):
        reminded = T0 + 24 * HOUR_MS - 10 * MINUTE_MS
        assert decide_failure(_open(last_post=reminded), SIGNATURE, T0 + 47 * HOUR_MS, **REPEAT).post is None
        decision = decide_failure(_open(last_post=reminded), SIGNATURE, T0 + 47 * HOUR_MS + 40 * MINUTE_MS, **REPEAT)
        assert (decision.post, decision.reminder) == ("failure", True)

    def test_an_outage_without_a_thread_reminds_at_top_level(self):
        decision = decide_failure(_open(thread=""), SIGNATURE, T0 + 24 * HOUR_MS, **REPEAT)
        assert (decision.post, decision.thread) == ("failure", None)
        assert FAILURE_THREAD_TAG not in decision.state


GROUPED_EVENTS = ("failure", "resolved")


def _fail(hook, store, root, start, node="observe_and_predict", error=None, **stamp_kwargs):
    """Fail the step running *node* in run *root*, which started at *start*.

    As in Azure ML, only ``AZUREML_RUN_ID`` names the step run: MLflow removed ``MLFLOW_RUN_ID``.
    """
    store.add(root, start=start)
    step = f"{root}/{node}"
    store.add(step, {"kedro.node_name": node}, root=root, status="FAILED")
    stamp(events=stamp_kwargs.pop("events", GROUPED_EVENTS), group_failures=True, **stamp_kwargs)
    os.environ.update({
        "AZUREML_ROOT_RUN_ID": root,
        "AZUREML_RUN_ID": step,
        "MLFLOW_EXPERIMENT_NAME": "exp",
        KEDRO_AZUREML_MLFLOW_NODE_NAME: node,
    })
    with patch.dict("sys.modules", {"mlflow": store}):
        hook.on_pipeline_error(error or ValueError(f"no data at {start}"))


def _finish(hook, store, root, start, *, killed=(), **stamp_kwargs):
    """Run the poster of run *root*, which started at *start*, with *killed* sibling leaves."""
    store.add(root, start=start)
    for name in killed:
        store.add(f"{root}/{name}", {"kedro.node_name": name}, root=root, status="KILLED")
    events = stamp_kwargs.pop("events", GROUPED_EVENTS)
    stamp(events=events, group_failures=True, poster=True, siblings=",".join(killed), **stamp_kwargs)
    os.environ.update({"AZUREML_ROOT_RUN_ID": root, "MLFLOW_EXPERIMENT_NAME": "exp"})
    with patch.dict("sys.modules", {"mlflow": store}):
        hook.after_pipeline_run()


def _texts(urlopen):
    return [body["text"] for _, body, _ in urlopen]


class TestFailureGrouping:
    """A failing step of a grouped job posts once per failure outage and records it."""

    def test_the_same_failure_on_every_run_posts_once(self, hook, urlopen):
        store = mlflow_store()
        for index in range(3):
            _fail(hook, store, f"run-{index}", T0 + index * HOUR_MS)

        assert len(urlopen) == 1
        assert _texts(urlopen)[0].startswith("[failure] Job A (pipeline training, env prod) failed in node observe_and")
        assert store.tags["run-2/observe_and_predict"][FAILURE_SIGNATURE_TAG] == SIGNATURE
        assert store.tags["run-2/observe_and_predict"][FAILING_SINCE_TAG] == str(T0)
        assert store.tags["run-2"] == {FAILURE_STATE_TAG: "failing", FAILURE_JOB_TAG: "job-a"}

    @pytest.mark.parametrize(
        ("node", "error"), [("prepare_observation_data", ValueError("x")), ("observe_and_predict", KeyError("x"))]
    )
    def test_another_node_or_exception_type_posts_again(self, hook, urlopen, node, error):
        store = mlflow_store()
        _fail(hook, store, "run-0", T0)
        _fail(hook, store, "run-1", T0 + HOUR_MS, node=node, error=error)

        assert len(urlopen) == 2

    def test_a_failure_after_a_finished_run_posts_again(self, hook, urlopen):
        store = mlflow_store()
        _fail(hook, store, "run-0", T0)
        _finish(hook, store, "run-1", T0 + HOUR_MS)
        _fail(hook, store, "run-2", T0 + 2 * HOUR_MS)

        assert [text.split()[0] for text in _texts(urlopen)] == ["[failure]", "[resolved]", "[failure]"]

    def test_two_steps_failing_differently_in_one_run_are_two_outages(self, hook, urlopen):
        store = mlflow_store()
        _fail(hook, store, "run-0", T0, node="fit_a")
        _fail(hook, store, "run-0", T0, node="fit_b", error=KeyError("x"))
        _fail(hook, store, "run-1", T0 + HOUR_MS, node="fit_a")

        assert len(urlopen) == 2
        assert store.tags["run-0/fit_a"][FAILURE_SIGNATURE_TAG] == "fit_a|ValueError"
        assert store.tags["run-0/fit_b"][FAILURE_SIGNATURE_TAG] == "fit_b|KeyError"

    def test_the_first_failure_opens_a_thread_and_the_reminder_replies_in_it(self, hook, urlopen):
        store = mlflow_store()
        urlopen.reply = b'{"ok": true, "ts": "500.1"}'
        _fail(hook, store, "run-0", T0, api=True)
        urlopen.reply = b'{"ok": true, "ts": "600.1"}'
        _fail(hook, store, "run-1", T0 + 24 * HOUR_MS - 10 * MINUTE_MS, api=True)

        first, reminder = (body for _, body, _ in urlopen)
        assert "thread_ts" not in first
        assert store.tags["run-0/observe_and_predict"][FAILURE_THREAD_TAG] == "500.1"
        assert (reminder["thread_ts"], reminder["reply_broadcast"]) == ("500.1", True)
        assert reminder["text"].startswith("[failure] reminder: Job A")
        assert "since 2026-12-12T16:00:00+00:00" in reminder["text"]
        assert store.tags["run-1/observe_and_predict"][FAILURE_THREAD_TAG] == "500.1"

    def test_a_run_that_started_later_is_not_the_previous_run(self, hook, urlopen):
        store = mlflow_store()
        _fail(hook, store, "run-930", T0 + 30 * MINUTE_MS)
        _fail(hook, store, "run-900", T0)

        assert len(urlopen) == 2

    def test_failing_runs_stay_out_of_the_degraded_lookup(self, hook, urlopen):
        store = mlflow_store()
        store.add("degraded", {JOB_NAME_TAG: "job-a", **_degraded()}, start=T0 - HOUR_MS)
        for index in range(PREVIOUS_RUNS_SCANNED + 10):
            _fail(hook, store, f"run-{index}", T0 + index * HOUR_MS)

        assert JOB_NAME_TAG not in store.tags["run-0"]
        previous = NotificationHook._previous_run_tags(store.MlflowClient(), "exp-1", "job-a", "next")
        assert previous[STATE_TAG] == "degraded"

    @pytest.mark.parametrize(
        ("fail", "logged"),
        [
            (FAILURE_JOB_TAG, "could not read the job's previous failure: RuntimeError"),
            ("get_run", "could not read the job's root run: RuntimeError"),
        ],
    )
    def test_an_unreadable_history_posts_every_failure(self, hook, urlopen, caplog, fail, logged):
        store = mlflow_store(fail=fail)
        with caplog.at_level(logging.WARNING):
            _fail(hook, store, "run-0", T0)
            _fail(hook, store, "run-1", T0 + HOUR_MS)

        assert [text.split()[0] for text in _texts(urlopen)] == ["[failure]", "[failure]"]
        assert logged in caplog.text

    def test_a_client_that_cannot_be_built_posts_the_failure(self, hook, urlopen, caplog):
        store = mlflow_store()
        store.MlflowClient.side_effect = RuntimeError("no tracking store")
        with caplog.at_level(logging.WARNING):
            _fail(hook, store, "run-0", T0)

        assert len(urlopen) == 1
        assert "could not read the job's root run: RuntimeError" in caplog.text

    def test_a_refused_first_message_is_posted_again_as_a_first_message(self, hook, urlopen):
        store = mlflow_store()
        urlopen.reply = b'{"ok": false, "error": "channel_not_found"}'
        _fail(hook, store, "run-0", T0, api=True)
        urlopen.reply = b'{"ok": true, "ts": "500.1"}'
        _fail(hook, store, "run-1", T0 + HOUR_MS, api=True)
        _fail(hook, store, "run-2", T0 + 2 * HOUR_MS, api=True)

        assert store.tags["run-0/observe_and_predict"][FAILURE_LAST_POST_TAG] == "0"
        assert len(urlopen) == 2
        assert urlopen[1][1]["text"].startswith("[failure] Job A")
        assert "thread_ts" not in urlopen[1][1]
        assert store.tags["run-1/observe_and_predict"][FAILURE_THREAD_TAG] == "500.1"
        assert store.tags["run-1/observe_and_predict"][FAILING_SINCE_TAG] == str(T0)

    def test_a_refused_reminder_is_posted_by_the_next_run(self, hook, urlopen):
        store = mlflow_store()
        urlopen.reply = b'{"ok": true, "ts": "500.1"}'
        _fail(hook, store, "run-0", T0, api=True)
        urlopen.reply = b'{"ok": false, "error": "ratelimited"}'
        _fail(hook, store, "run-1", T0 + 24 * HOUR_MS, api=True)
        urlopen.reply = b'{"ok": true, "ts": "600.1"}'
        _fail(hook, store, "run-2", T0 + 25 * HOUR_MS, api=True)

        assert store.tags["run-1/observe_and_predict"][FAILURE_LAST_POST_TAG] == str(T0)
        assert len(urlopen) == 3
        assert urlopen[2][1]["text"].startswith("[failure] reminder: Job A")
        assert urlopen[2][1]["thread_ts"] == "500.1"

    def test_a_run_without_a_failure_state_is_not_the_previous_run(self, hook, urlopen):
        store = mlflow_store()
        _fail(hook, store, "run-0", T0)
        store.add("run-1", {FAILURE_JOB_TAG: "job-a"}, start=T0 + HOUR_MS)
        _fail(hook, store, "run-2", T0 + 2 * HOUR_MS)

        assert len(urlopen) == 1

    def test_an_unrecordable_outage_still_posts(self, hook, urlopen, caplog):
        with caplog.at_level(logging.WARNING):
            _fail(hook, mlflow_store(fail="set_tag"), "run-0", T0)

        assert len(urlopen) == 1
        assert f"could not record {FAILURE_SIGNATURE_TAG}: RuntimeError" in caplog.text

    def test_a_step_without_a_run_id_posts_and_records_the_root_only(self, hook, urlopen, caplog):
        store = mlflow_store()
        store.add("run-0", start=T0)
        stamp(events=GROUPED_EVENTS, group_failures=True)
        os.environ.update({"AZUREML_ROOT_RUN_ID": "run-0", "MLFLOW_EXPERIMENT_NAME": "exp"})
        del os.environ["AZUREML_RUN_ID"]
        with patch.dict("sys.modules", {"mlflow": store}), caplog.at_level(logging.WARNING):
            hook.on_pipeline_error(ValueError("x"))

        assert len(urlopen) == 1
        assert store.tags["run-0"][FAILURE_STATE_TAG] == "failing"
        assert "no step run id; not recording the failure outage" in caplog.text

    def test_without_an_experiment_the_failure_posts(self, hook, urlopen, caplog):
        stamp(events=GROUPED_EVENTS, group_failures=True)
        with patch.dict("sys.modules", {"mlflow": mlflow_store()}), caplog.at_level(logging.WARNING):
            hook.on_pipeline_error(ValueError("x"))

        assert len(urlopen) == 1
        assert "no experiment or root run; not reading the job's outage state" in caplog.text

    def test_without_mlflow_the_failure_posts_with_no_since(self, hook, urlopen, caplog):
        seen = []
        stamp(events=GROUPED_EVENTS, group_failures=True, payload="tests.test_notify_hook:build_blocks")
        with (
            patch.dict("sys.modules", {"mlflow": None}),
            patch("tests.test_notify_hook.build_blocks", side_effect=lambda e: seen.append(e) or {"text": "x"}),
            caplog.at_level(logging.WARNING),
        ):
            hook.on_pipeline_error(ValueError("x"))

        assert [(event.event, event.reminder, event.failing_since) for event in seen] == [("failure", False, None)]
        assert "mlflow is not installed; not reading the job's outage state" in caplog.text


class TestFailureResolution:
    """The poster of a grouped job resolves failure outages and reports killed steps."""

    def test_a_finished_run_resolves_each_open_outage_in_its_thread(self, hook, urlopen):
        store = mlflow_store()
        urlopen.reply = b'{"ok": true, "ts": "500.2"}'
        _fail(hook, store, "run-0", T0, node="fit_b", error=KeyError("x"), api=True)
        urlopen.reply = b'{"ok": true, "ts": "500.1"}'
        _fail(hook, store, "run-0", T0, node="fit_a", api=True)
        _finish(hook, store, "run-1", T0 + HOUR_MS, api=True)

        resolved = [body for _, body, _ in urlopen[2:]]
        assert [(body["thread_ts"], body["reply_broadcast"]) for body in resolved] == [
            ("500.1", True),
            ("500.2", True),
        ]
        assert resolved[0]["text"].startswith(
            "[resolved] Job A (pipeline training, env prod) no longer fails in node fit_a "
            "(ValueError, since 2026-12-12T16:00:00+00:00)."
        )
        assert store.tags["run-1"] == {FAILURE_STATE_TAG: "clean", FAILURE_JOB_TAG: "job-a"}

    def test_a_finished_run_reports_a_degraded_step_and_resolves_the_outage(self, hook, urlopen):
        store = mlflow_store()
        _fail(hook, store, "run-0", T0)
        store.add("run-1/prepare", _step("prepare", EMPTY), root="run-1")
        _finish(hook, store, "run-1", T0 + HOUR_MS, events=("success", "failure", "warning", "resolved"))

        assert [text.split()[0] for text in _texts(urlopen)] == ["[failure]", "[warning]", "[resolved]"]
        assert (store.tags["run-1"][STATE_TAG], store.tags["run-1"][FAILURE_STATE_TAG]) == ("degraded", "clean")

    def test_a_finished_run_after_a_finished_run_posts_nothing(self, hook, urlopen):
        store = mlflow_store()
        _finish(hook, store, "run-0", T0)
        _finish(hook, store, "run-1", T0 + HOUR_MS)

        assert urlopen == []

    def test_an_outage_replaced_by_another_failure_is_not_resolved(self, hook, urlopen):
        store = mlflow_store()
        _fail(hook, store, "run-0", T0)
        _fail(hook, store, "run-1", T0 + HOUR_MS, node="prepare_observation_data")
        _finish(hook, store, "run-2", T0 + 2 * HOUR_MS)

        assert len(urlopen) == 3
        assert "no longer fails in node prepare_observation_data" in _texts(urlopen)[2]

    def test_an_older_run_finishing_late_does_not_resolve_a_newer_outage(self, hook, urlopen):
        store = mlflow_store()
        _fail(hook, store, "run-930", T0 + 30 * MINUTE_MS)
        _finish(hook, store, "run-900", T0)
        _fail(hook, store, "run-next", T0 + 21 * HOUR_MS)

        assert [text.split()[0] for text in _texts(urlopen)] == ["[failure]"]
        assert store.tags["run-900"][FAILURE_STATE_TAG] == "clean"

    def test_unsubscribed_resolved_posts_nothing_but_marks_the_run_clean(self, hook, urlopen):
        store = mlflow_store()
        _fail(hook, store, "run-0", T0, events=("failure",))
        _finish(hook, store, "run-1", T0 + HOUR_MS, events=("failure",))

        assert len(urlopen) == 1
        assert store.tags["run-1"][FAILURE_STATE_TAG] == "clean"

    def test_killed_leaves_are_one_outage_each_and_grouped_across_runs(self, hook, urlopen):
        store = mlflow_store()
        _finish(hook, store, "run-0", T0, killed=("leaf_a", "leaf_b"))
        _finish(hook, store, "run-1", T0 + HOUR_MS, killed=("leaf_a",))

        assert len(urlopen) == 2
        assert all("step ended without reporting" in text for text in _texts(urlopen))
        assert store.tags["run-0/leaf_a"][FAILURE_SIGNATURE_TAG] == "leaf_a|StepEndedWithoutReporting"
        assert store.tags["run-1/leaf_a"][FAILING_SINCE_TAG] == str(T0)
        assert store.tags["run-1"][FAILURE_STATE_TAG] == "failing"

    def test_unreadable_step_runs_still_report_killed_leaves(self, hook, urlopen, caplog):
        store = mlflow_store(fail=ROOT_RUN_TAG)
        store.add("run-0", start=T0)
        stamp(events=GROUPED_EVENTS, group_failures=True)
        os.environ.update({"AZUREML_ROOT_RUN_ID": "run-0", "MLFLOW_EXPERIMENT_NAME": "exp"})
        definition = json.loads(os.environ[KEDRO_AZUREML_NOTIFY])
        with patch.dict("sys.modules", {"mlflow": store}), caplog.at_level(logging.WARNING):
            hook._report_unreported(definition, ("leaf_a",))

        assert len(urlopen) == 1
        assert "could not read the job's step runs: RuntimeError" in caplog.text
        assert "no step run id" in caplog.text

    def test_killed_leaves_without_a_run_context_post_without_state(self, hook, urlopen):
        store = mlflow_store(fail="get_run")
        _finish(hook, store, "run-0", T0, killed=("leaf_a",))

        assert len(urlopen) == 1
        assert FAILURE_SIGNATURE_TAG not in store.tags["run-0/leaf_a"]

    def test_an_unreadable_run_still_finishes_quietly(self, hook, urlopen):
        _finish(hook, mlflow_store(fail="get_run"), "run-0", T0)

        assert urlopen == []

    def test_an_unreadable_history_resolves_nothing_and_marks_the_run_clean(self, hook, urlopen, caplog):
        store = mlflow_store(fail=FAILURE_JOB_TAG)
        with caplog.at_level(logging.WARNING):
            _finish(hook, store, "run-0", T0)

        assert urlopen == []
        assert store.tags["run-0"][FAILURE_STATE_TAG] == "clean"

    def test_an_unrecordable_clean_state_still_resolves(self, hook, urlopen, caplog):
        store = mlflow_store()
        _fail(hook, store, "run-0", T0)
        store.MlflowClient.return_value.set_tag.side_effect = RuntimeError("tag refused")
        with caplog.at_level(logging.WARNING):
            _finish(hook, store, "run-1", T0 + HOUR_MS)

        assert [text.split()[0] for text in _texts(urlopen)] == ["[failure]", "[resolved]"]
        assert f"could not record {FAILURE_STATE_TAG}: RuntimeError" in caplog.text


class TestUngroupedFailures:
    """Without ``group_failures`` every failing run posts, as before."""

    def test_an_unreported_sibling_carries_its_error_type(self, hook, urlopen):
        seen = []
        stamp(poster=True, siblings="leaf_a", payload="tests.test_notify_hook:build_blocks")
        os.environ["MLFLOW_EXPERIMENT_NAME"] = "exp"
        with (
            patch.dict("sys.modules", {"mlflow": fake_mlflow([[_run("leaf_a", "KILLED")]])}),
            patch("tests.test_notify_hook.build_blocks", side_effect=lambda e: seen.append(e) or {"text": "x"}),
        ):
            hook.after_pipeline_run()

        assert [event.error_type for event in seen] == ["StepEndedWithoutReporting"]

    def test_two_failing_runs_each_post_in_their_start_thread(self, hook, urlopen, slack):
        slack.tags.update({"run-0": {THREAD_TAG: "1.1"}, "run-1": {THREAD_TAG: "2.2"}})
        urlopen.reply = b'{"ok": true}'
        for root in ("run-0", "run-1"):
            stamp(api=True)
            os.environ["AZUREML_ROOT_RUN_ID"] = root
            hook.on_pipeline_error(ValueError("same"))

        assert [body["thread_ts"] for _, body, _ in urlopen] == ["1.1", "2.2"]
        assert not any(FAILURE_STATE_TAG in tags for tags in slack.tags.values())
