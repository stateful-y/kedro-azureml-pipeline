"""Tests for MlflowAzureMLHook and MLflow integration."""

import logging
import os
from unittest.mock import MagicMock, patch

import pytest
from kedro.framework.hooks import hook_impl
from kedro.framework.hooks.manager import _create_hook_manager

from kedro_azureml_pipeline.constants import (
    KEDRO_AZUREML_MLFLOW_ENABLED,
    KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME,
    KEDRO_AZUREML_MLFLOW_NODE_NAME,
    KEDRO_AZUREML_MLFLOW_RUN_NAME,
)
from kedro_azureml_pipeline.hooks.mlflow import MlflowAzureMLHook

MLFLOW_ENV_VARS = [
    KEDRO_AZUREML_MLFLOW_ENABLED,
    KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME,
    KEDRO_AZUREML_MLFLOW_NODE_NAME,
    KEDRO_AZUREML_MLFLOW_RUN_NAME,
    "MLFLOW_EXPERIMENT_NAME",
    "MLFLOW_RUN_ID",
    "AZUREML_RUN_ID",
    "KEDRO_ENV",
]


@pytest.fixture(autouse=True)
def clean_env():
    """Remove MLflow-related env vars before and after each test."""
    saved = {k: os.environ.pop(k, None) for k in MLFLOW_ENV_VARS}
    yield
    for k in MLFLOW_ENV_VARS:
        os.environ.pop(k, None)
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v


@pytest.fixture
def hook():
    return MlflowAzureMLHook()


class TestAfterContextCreated:
    """``after_context_created`` hook env-var setup."""

    def test_noop_when_disabled(self, hook):
        """Hook does nothing when KEDRO_AZUREML_MLFLOW_ENABLED != '1'."""
        hook.after_context_created(context=MagicMock())
        assert "MLFLOW_EXPERIMENT_NAME" not in os.environ

    def test_sets_experiment_name_env_var(self, hook):
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME] = "my-experiment"

        hook.after_context_created(context=MagicMock())

        assert os.environ["MLFLOW_EXPERIMENT_NAME"] == "my-experiment"

    def test_skips_when_no_experiment_name(self, hook):
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"

        hook.after_context_created(context=MagicMock())

        assert "MLFLOW_EXPERIMENT_NAME" not in os.environ

    def test_sets_env_var_even_when_mlflow_run_id_set(self, hook):
        """MLFLOW_EXPERIMENT_NAME is set unconditionally; before_pipeline_run
        will correct the active experiment from the run metadata."""
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME] = "job-experiment"
        os.environ["MLFLOW_RUN_ID"] = "aml-run-123"

        hook.after_context_created(context=MagicMock())

        assert os.environ["MLFLOW_EXPERIMENT_NAME"] == "job-experiment"


class TestBeforePipelineRun:
    """``before_pipeline_run`` hook MLflow run lifecycle."""

    def test_noop_when_disabled(self, hook):
        hook.before_pipeline_run(
            run_params={"pipeline_name": "test"},
            pipeline=MagicMock(),
            catalog=MagicMock(),
        )

    @patch("kedro_azureml_pipeline.hooks.mlflow.mlflow", create=True)
    def test_noop_when_no_active_run(self, mock_mlflow, hook):
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"

        # Import and patch at module level
        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            mock_mlflow.active_run.return_value = None
            hook.before_pipeline_run(
                run_params={"pipeline_name": "test"},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )
            mock_mlflow.set_tags.assert_not_called()

    def test_starts_run_with_correct_experiment(self, hook):
        """When MLFLOW_RUN_ID is set by AzureML, the hook should fetch the
        run's experiment ID via get_run() and call set_experiment(experiment_id=...)
        before start_run() to align with the run's actual experiment."""
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME] = "job-experiment"
        os.environ["MLFLOW_RUN_ID"] = "aml-run-123"

        mock_mlflow = MagicMock()
        # First call (before we start): no active run.
        # Second call (after start_run): return the run.
        mock_active_run = MagicMock()
        mock_active_run.info.run_id = "aml-run-123"
        mock_mlflow.active_run.side_effect = [None, mock_active_run]

        # MlflowClient().get_run() returns run info with experiment_id
        mock_run_info = MagicMock()
        mock_run_info.info.experiment_id = "exp-actual-456"
        mock_mlflow.MlflowClient().get_run.return_value = mock_run_info

        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            hook.before_pipeline_run(
                run_params={},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )

        mock_mlflow.MlflowClient().get_run.assert_called_once_with("aml-run-123")
        mock_mlflow.set_experiment.assert_called_once_with(experiment_id="exp-actual-456")
        mock_mlflow.start_run.assert_called_once_with(run_id="aml-run-123")

    def test_uses_experiment_id_from_run_not_env(self, hook):
        """The experiment ID passed to set_experiment must come from the fetched
        run metadata, not from the MLFLOW_EXPERIMENT_NAME env var."""
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME] = "wrong-experiment"
        os.environ["MLFLOW_RUN_ID"] = "aml-run-789"

        mock_mlflow = MagicMock()
        mock_active_run = MagicMock()
        mock_active_run.info.run_id = "aml-run-789"
        mock_mlflow.active_run.side_effect = [None, mock_active_run]

        mock_run_info = MagicMock()
        mock_run_info.info.experiment_id = "exp-correct-id"
        mock_mlflow.MlflowClient().get_run.return_value = mock_run_info

        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            hook.before_pipeline_run(
                run_params={},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )

        # Must use the experiment_id from run metadata, not experiment_name from env
        mock_mlflow.set_experiment.assert_called_once_with(experiment_id="exp-correct-id")
        # Must NOT have been called with the env var experiment name
        for call in mock_mlflow.set_experiment.call_args_list:
            assert call != (("wrong-experiment",),)

    def test_skips_start_run_when_no_mlflow_run_id(self, hook):
        """Without MLFLOW_RUN_ID, the hook sets the experiment but does not
        start a run (lets kedro-mlflow handle it)."""
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME] = "job-experiment"

        mock_mlflow = MagicMock()
        mock_mlflow.active_run.return_value = None

        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            hook.before_pipeline_run(
                run_params={},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )

        mock_mlflow.set_experiment.assert_called_once_with("job-experiment")
        mock_mlflow.start_run.assert_not_called()

    def test_skips_experiment_override_when_run_already_active(self, hook):
        """If a run is already active, the hook should not start another."""
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME] = "job-experiment"
        os.environ["MLFLOW_RUN_ID"] = "aml-run-123"

        mock_mlflow = MagicMock()
        mock_active_run = MagicMock()
        mock_active_run.info.run_id = "aml-run-123"
        mock_mlflow.active_run.return_value = mock_active_run

        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            hook.before_pipeline_run(
                run_params={},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )

        mock_mlflow.set_experiment.assert_not_called()
        mock_mlflow.start_run.assert_not_called()

    def test_tags_active_run(self, hook):
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_NODE_NAME] = "train_model"
        os.environ[KEDRO_AZUREML_MLFLOW_RUN_NAME] = "my-pipeline"
        os.environ["KEDRO_ENV"] = "prod"

        mock_mlflow = MagicMock()
        mock_active_run = MagicMock()
        mock_active_run.info.run_id = "run-123"
        mock_mlflow.active_run.return_value = mock_active_run

        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            hook.before_pipeline_run(
                run_params={"pipeline_name": "__default__"},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )

        mock_mlflow.set_tags.assert_called_once()
        tags = mock_mlflow.set_tags.call_args[0][0]
        assert tags["kedro.node_name"] == "train_model"
        assert tags["kedro.pipeline_run_name"] == "my-pipeline"
        assert tags["kedro.env"] == "prod"
        assert tags["kedro.pipeline_name"] == "__default__"

    def test_sets_child_run_name(self, hook):
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_NODE_NAME] = "train_model"
        os.environ[KEDRO_AZUREML_MLFLOW_RUN_NAME] = "my-pipeline"

        mock_mlflow = MagicMock()
        mock_active_run = MagicMock()
        mock_active_run.info.run_id = "run-123"
        mock_mlflow.active_run.return_value = mock_active_run

        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            hook.before_pipeline_run(
                run_params={},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )

        mock_mlflow.MlflowClient().set_tag.assert_called_once_with(
            "run-123", "mlflow.runName", "my-pipeline :: train_model"
        )

    def test_child_run_name_without_run_name(self, hook):
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
        os.environ[KEDRO_AZUREML_MLFLOW_NODE_NAME] = "train_model"

        mock_mlflow = MagicMock()
        mock_active_run = MagicMock()
        mock_active_run.info.run_id = "run-123"
        mock_mlflow.active_run.return_value = mock_active_run

        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            hook.before_pipeline_run(
                run_params={},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )

        mock_mlflow.MlflowClient().set_tag.assert_called_once_with("run-123", "mlflow.runName", "train_model")

    def test_graceful_when_mlflow_not_installed(self, hook):
        """Hook should not crash when mlflow is not importable."""
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"

        with patch.dict("sys.modules", {"mlflow": None}):
            # Should not raise
            hook.before_pipeline_run(
                run_params={},
                pipeline=MagicMock(),
                catalog=MagicMock(),
            )


def _fail(hook, error=None):
    hook.on_pipeline_error(
        error=error or RuntimeError("something broke"), run_params={}, pipeline=MagicMock(), catalog=MagicMock()
    )


@pytest.fixture
def failing_step():
    """A step of an Azure ML job with the MLflow integration on and no active run left."""
    os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"
    os.environ[KEDRO_AZUREML_MLFLOW_NODE_NAME] = "train_model"
    os.environ["AZUREML_RUN_ID"] = "step-1"
    mock_mlflow = MagicMock()
    mock_mlflow.active_run.return_value = None
    with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
        yield mock_mlflow


def _tags(mock_mlflow):
    return [c.args for c in mock_mlflow.MlflowClient.return_value.set_tag.call_args_list]


class TestOnPipelineError:
    """``on_pipeline_error`` tags the failed step's run by id."""

    def test_noop_when_disabled(self, hook, caplog):
        mock_mlflow = MagicMock()
        with patch.dict("sys.modules", {"mlflow": mock_mlflow}), caplog.at_level(logging.WARNING):
            _fail(hook)

        mock_mlflow.MlflowClient.assert_not_called()
        assert not caplog.records

    def test_tags_the_azureml_step_run_when_no_run_is_active(self, hook, failing_step):
        _fail(hook)

        assert _tags(failing_step) == [
            ("step-1", "kedro.error", "something broke"),
            ("step-1", "kedro.failed_node", "train_model"),
        ]

    def test_tags_the_mlflow_run_id_when_it_is_set(self, hook, failing_step):
        os.environ["MLFLOW_RUN_ID"] = "run-a"

        _fail(hook)

        assert {args[0] for args in _tags(failing_step)} == {"run-a"}

    def test_truncates_long_error_message(self, hook, failing_step):
        _fail(hook, RuntimeError("x" * 500))

        assert _tags(failing_step)[0] == ("step-1", "kedro.error", "x" * 250)

    def test_an_error_without_a_readable_message_is_tagged_with_its_type(self, hook, failing_step):
        class UnreadableError(RuntimeError):
            def __str__(self):
                raise ValueError("no message")

        _fail(hook, UnreadableError())

        assert _tags(failing_step)[0] == ("step-1", "kedro.error", "UnreadableError")

    def test_without_a_node_only_the_error_is_tagged(self, hook, failing_step):
        del os.environ[KEDRO_AZUREML_MLFLOW_NODE_NAME]

        _fail(hook)

        assert _tags(failing_step) == [("step-1", "kedro.error", "something broke")]

    def test_without_a_run_id_nothing_is_written(self, hook, failing_step, caplog):
        del os.environ["AZUREML_RUN_ID"]

        with caplog.at_level(logging.WARNING):
            _fail(hook)

        failing_step.MlflowClient.assert_not_called()
        assert "no step run id; not recording the step's error" in caplog.text

    def test_a_refused_write_is_logged_and_not_raised(self, hook, failing_step, caplog):
        failing_step.MlflowClient.return_value.set_tag.side_effect = RuntimeError("down")

        with caplog.at_level(logging.WARNING):
            _fail(hook)

        assert "could not record kedro.error: RuntimeError" in caplog.text
        assert "could not record kedro.failed_node: RuntimeError" in caplog.text

    def test_a_client_that_cannot_be_built_is_logged_and_not_raised(self, hook, failing_step, caplog):
        failing_step.MlflowClient.side_effect = RuntimeError("no tracking uri")

        with caplog.at_level(logging.WARNING):
            _fail(hook)

        assert "could not record the step's error: RuntimeError" in caplog.text

    def test_the_tags_are_written_before_kedro_mlflow_ends_the_run(self, failing_step):
        # Registered after the plugin hook, kedro-mlflow's hook would run first without tryfirst.
        calls = []
        failing_step.MlflowClient.return_value.set_tag.side_effect = lambda run_id, key, value: calls.append(key)
        failing_step.end_run.side_effect = lambda *args, **kwargs: calls.append("end_run")

        class KedroMlflowHook:
            @hook_impl
            def on_pipeline_error(self, error, run_params, pipeline, catalog):
                import mlflow

                mlflow.end_run("FAILED")

        hook_manager = _create_hook_manager()
        hook_manager.register(MlflowAzureMLHook())
        hook_manager.register(KedroMlflowHook())
        hook_manager.hook.on_pipeline_error(
            error=RuntimeError("boom"), run_params={}, pipeline=MagicMock(), catalog=MagicMock()
        )

        assert calls == ["kedro.error", "kedro.failed_node", "end_run"]

    def test_noop_when_mlflow_not_installed(self, hook):
        """When mlflow is not importable, ``on_pipeline_error`` is a no-op."""
        os.environ[KEDRO_AZUREML_MLFLOW_ENABLED] = "1"

        import builtins

        real_import = builtins.__import__

        def mock_import(name, *args, **kwargs):
            if name == "mlflow":
                raise ImportError("no mlflow")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=mock_import):
            _fail(hook)
