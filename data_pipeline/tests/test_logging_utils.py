import logging

from data_pipeline.src.common import logging_utils


def test_configure_stage_logging_writes_stage_messages_to_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_PIPELINE_LOG_DIR", str(tmp_path))
    logger = logging.getLogger("test.stage.logger")

    logging_utils.configure_stage_logging(logger, "stage.log")

    try:
        logger.info("stage message")
        assert "stage message" in (tmp_path / "stage.log").read_text()
    finally:
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()
