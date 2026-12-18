"""Hook that coordinates kedro-mlflow behavior when running inside Azure ML.

This hook fires **before** kedro-mlflow's own hook (via ``tryfirst=True``)
and sets environment variables / MLflow run metadata so that kedro-mlflow
logs to the correct experiment and tags each child run with node context.
When a step fails, it tags the step's run with the error. The notification hook
shares ``get_step_run_id_or_none`` and ``set_run_tags`` with it.

The hook is completely inactive unless the ``KEDRO_AZUREML_MLFLOW_ENABLED``
environment variable is set to ``"1"`` (injected by the pipeline generator).
"""

import logging
import os
from collections.abc import Mapping
from typing import Any

from kedro.framework.hooks import hook_impl

from kedro_azureml_pipeline.constants import (
    ERROR_HEAD_CHARS,
    ERROR_TAG,
    KEDRO_AZUREML_MLFLOW_ENABLED,
    KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME,
    KEDRO_AZUREML_MLFLOW_NODE_NAME,
    KEDRO_AZUREML_MLFLOW_RUN_NAME,
)

logger = logging.getLogger(__name__)


def get_step_run_id_or_none() -> str | None:
    """Return ``MLFLOW_RUN_ID``, else ``AZUREML_RUN_ID``, else ``None``.

    MLflow's ``start_run`` deletes ``MLFLOW_RUN_ID`` when it resumes a run from it, and
    ``end_run`` deletes it too, so ``AZUREML_RUN_ID`` is the fallback: Azure ML names a step job
    after its MLflow run.

    Returns
    -------
    str or None
        The step's run id, or ``None`` when neither variable is set.
    """
    return os.environ.get("MLFLOW_RUN_ID") or os.environ.get("AZUREML_RUN_ID") or None


def set_run_tags(client: Any, run_id: str, tags: Mapping[str, str]) -> None:
    """Write *tags* on run *run_id*, logging each tag that cannot be written. Never raises.

    Parameters
    ----------
    client : mlflow.MlflowClient
        The tracking client.
    run_id : str
        The run to tag.
    tags : Mapping of str to str
        Tag names and values.
    """
    for key, value in tags.items():
        try:
            client.set_tag(run_id, key, value)
        except Exception as exc:  # noqa: BLE001
            logger.warning("kedro-azureml-pipeline: could not record %s: %s", key, type(exc).__name__)


def _is_mlflow_integration_active() -> bool:
    """Check whether the Azure ML MLflow integration is enabled.

    Returns
    -------
    bool
        ``True`` if ``KEDRO_AZUREML_MLFLOW_ENABLED`` equals ``"1"``.
    """
    return os.environ.get(KEDRO_AZUREML_MLFLOW_ENABLED) == "1"


class MlflowAzureMLHook:
    """Coordinates kedro-mlflow inside Azure ML pipeline component jobs.

    Lifecycle
    ---------
    1. ``after_context_created`` (``tryfirst``): pre-sets
       ``MLFLOW_EXPERIMENT_NAME`` so kedro-mlflow picks it up.
    2. ``before_pipeline_run``: tags the active MLflow child run with
       node name, pipeline name, and kedro environment.
    3. ``on_pipeline_error`` (``tryfirst``): tags the step's run, by id, with the error and the
       failed node before kedro-mlflow ends the run.

    See Also
    --------
    [AzureMLPipelineGenerator][kedro_azureml_pipeline.generator.AzureMLPipelineGenerator] : Injects MLflow env vars.
    [AzureMLLocalRunHook][kedro_azureml_pipeline.hooks.AzureMLLocalRunHook] : Companion hook for dataset config.
    """

    @hook_impl(tryfirst=True)
    def after_context_created(self, context) -> None:
        """Pre-set ``MLFLOW_EXPERIMENT_NAME`` for kedro-mlflow.

        Parameters
        ----------
        context : KedroContext
            Kedro project context.
        """
        if not _is_mlflow_integration_active():
            return

        experiment_name = os.environ.get(KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME)
        if experiment_name:
            os.environ["MLFLOW_EXPERIMENT_NAME"] = experiment_name
            logger.info("kedro-azureml-pipeline: set MLFLOW_EXPERIMENT_NAME=%s", experiment_name)

    @hook_impl(tryfirst=True)
    def before_pipeline_run(self, run_params, pipeline, catalog) -> None:
        """Tag the active MLflow run with Kedro metadata.

        Parameters
        ----------
        run_params : dict
            Parameters passed to the run command.
        pipeline : Pipeline
            Pipeline about to be run.
        catalog : DataCatalog
            Data catalog.
        """
        if not _is_mlflow_integration_active():
            return

        try:
            import mlflow
        except ImportError:
            logger.warning("kedro-azureml-pipeline: mlflow is not installed, skipping run tagging")
            return

        # Ensure the correct experiment is active before kedro-mlflow's hook
        # fires.  Without this, kedro-mlflow would resolve the experiment from
        # mlflow.yml (which may differ from the AzureML job experiment) and
        # pass a mismatched experiment_id to start_run(), causing an
        # MlflowException when MLFLOW_RUN_ID is set by AzureML.
        experiment_name = os.environ.get(KEDRO_AZUREML_MLFLOW_EXPERIMENT_NAME)
        if experiment_name and mlflow.active_run() is None:
            run_id = os.environ.get("MLFLOW_RUN_ID")
            if run_id:
                # The run already exists in AzureML under its own experiment.
                # kedro-mlflow may have called set_experiment() with a name
                # from mlflow.yml, setting _active_experiment_id to the wrong
                # value.  We must align it with the run's actual experiment
                # before calling start_run() to avoid an ID mismatch.
                client = mlflow.MlflowClient()
                run_info = client.get_run(run_id)
                mlflow.set_experiment(experiment_id=run_info.info.experiment_id)
                mlflow.start_run(run_id=run_id)
                logger.info(
                    "kedro-azureml-pipeline: resumed MLflow run %s (experiment_id=%s)",
                    run_id,
                    run_info.info.experiment_id,
                )
            else:
                mlflow.set_experiment(experiment_name)

        active_run = mlflow.active_run()
        if active_run is None:
            return

        node_name = os.environ.get(KEDRO_AZUREML_MLFLOW_NODE_NAME, "")
        run_name = os.environ.get(KEDRO_AZUREML_MLFLOW_RUN_NAME, "")
        kedro_env = os.environ.get("KEDRO_ENV", "")

        tags = {}
        if node_name:
            tags["kedro.node_name"] = node_name
        if run_name:
            tags["kedro.pipeline_run_name"] = run_name
        if kedro_env:
            tags["kedro.env"] = kedro_env
        if run_params.get("pipeline_name"):
            tags["kedro.pipeline_name"] = run_params["pipeline_name"]

        if tags:
            mlflow.set_tags(tags)
            logger.info("kedro-azureml-pipeline: tagged MLflow run with %s", tags)

        # Set the child run name to include the node name for clarity
        if node_name:
            child_run_name = f"{run_name} :: {node_name}" if run_name else node_name
            mlflow.MlflowClient().set_tag(active_run.info.run_id, "mlflow.runName", child_run_name)

    @hook_impl(tryfirst=True)
    def on_pipeline_error(self, error, run_params, pipeline, catalog) -> None:
        """Tag the failed step's MLflow run with ``kedro.error`` and ``kedro.failed_node``.

        Runs before kedro-mlflow's hook, which ends the run, so the tags are on the run before it
        is marked FAILED. The tags are written by run id, so a run that is no longer active is
        tagged too. Never raises: a missing run id or a failed write only logs a warning.

        Parameters
        ----------
        error : Exception
            The error that occurred.
        run_params : dict
            Parameters passed to the run command.
        pipeline : Pipeline
            Pipeline that failed.
        catalog : DataCatalog
            Data catalog.
        """
        if not _is_mlflow_integration_active():
            return

        try:
            import mlflow
        except ImportError:
            return

        run_id = get_step_run_id_or_none()
        if run_id is None:
            logger.warning("kedro-azureml-pipeline: no step run id; not recording the step's error")
            return
        try:
            client = mlflow.MlflowClient()
        except Exception as exc:  # noqa: BLE001
            logger.warning("kedro-azureml-pipeline: could not record the step's error: %s", type(exc).__name__)
            return
        try:
            message = str(error)
        except Exception:  # noqa: BLE001
            message = type(error).__name__
        tags = {ERROR_TAG: message[:ERROR_HEAD_CHARS]}
        node_name = os.environ.get(KEDRO_AZUREML_MLFLOW_NODE_NAME, "")
        if node_name:
            tags["kedro.failed_node"] = node_name
        set_run_tags(client, run_id, tags)


mlflow_azureml_hook = MlflowAzureMLHook()
