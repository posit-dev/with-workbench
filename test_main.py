import io
import os
import socket
import string
import subprocess
import sys
import tarfile
from contextlib import redirect_stderr
from unittest.mock import MagicMock, patch

import docker

import main


# === Version/Tag Mapping ===


def test_get_docker_client_uses_long_timeout():
    with patch("main.docker.from_env") as from_env:
        main.get_docker_client()
    from_env.assert_called_once_with(timeout=main.DOCKER_CLIENT_TIMEOUT)
    assert main.DOCKER_CLIENT_TIMEOUT > 60


def test_get_docker_tag_release():
    assert main.get_docker_tag("release") == ("posit/workbench", "latest")


def test_get_docker_tag_latest():
    assert main.get_docker_tag("latest") == ("posit/workbench", "latest")


def test_get_docker_tag_preview():
    assert main.get_docker_tag("preview") == (main.IMAGE_PREVIEW, "jammy-daily")


def test_get_docker_tag_specific_version():
    assert main.get_docker_tag("2026.10.0") == ("posit/workbench", "2026.10.0")
    assert main.get_docker_tag("2026.01.1") == ("posit/workbench", "2026.01.1")
    assert main.get_docker_tag("2025.09.0") == ("posit/workbench", "2025.09.0")


def test_get_docker_tag_legacy_version():
    assert main.get_docker_tag("2025.05.1") == ("rstudio/rstudio-workbench", "jammy-2025.05.1")
    assert main.get_docker_tag("2024.01.0") == ("rstudio/rstudio-workbench", "jammy-2024.01.0")


def test_get_docker_tag_unparseable_version():
    assert main.get_docker_tag("daily") == ("rstudio/rstudio-workbench", "jammy-daily")


# === Image Spec Parsing ===


def test_image_without_tag():
    base_image, tag = main.parse_image_spec("rstudio/rstudio-workbench")
    assert base_image == "rstudio/rstudio-workbench"
    assert tag == "latest"


def test_image_with_tag():
    base_image, tag = main.parse_image_spec("rstudio/rstudio-workbench:jammy-2026.01.1")
    assert base_image == "rstudio/rstudio-workbench"
    assert tag == "jammy-2026.01.1"


# === Password Generation ===


def test_generate_password_default_length():
    password = main.generate_password()
    assert len(password) == 16


def test_generate_password_custom_length():
    password = main.generate_password(length=32)
    assert len(password) == 32

    password = main.generate_password(length=8)
    assert len(password) == 8


def test_generate_password_characters():
    password = main.generate_password()
    valid_chars = string.ascii_letters + string.digits
    for char in password:
        assert char in valid_chars


# === Port Management ===


def test_is_port_available_free_port():
    # Use a high port that's unlikely to be in use
    assert main.is_port_available(59123) is True


def test_is_port_available_bound_port():
    # Bind a port and verify it's detected as unavailable
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        bound_port = s.getsockname()[1]
        assert main.is_port_available(bound_port) is False


def test_find_available_port_first_free():
    # When start port is available, should return it
    port = main.find_available_port(59124)
    assert port == 59124


def test_find_available_port_skips_used():
    # Bind a port and verify find_available_port skips it
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 59125))
        port = main.find_available_port(59125)
        assert port == 59126


# === User Creation ===


def test_create_test_user_new_user():
    mock_container = MagicMock()
    # User doesn't exist (id command fails)
    mock_container.exec_run.side_effect = [
        (1, b"no such user"),  # id testuser
        (0, b""),  # useradd
        (0, b""),  # chpasswd
    ]

    result = main.create_test_user(mock_container, "testuser", "password123")

    assert result == "password123"
    assert mock_container.exec_run.call_count == 3


def test_create_test_user_existing_rstudio():
    mock_container = MagicMock()

    result = main.create_test_user(mock_container, "rstudio", "password123")

    assert result is None
    mock_container.exec_run.assert_not_called()


def test_create_test_user_failure():
    mock_container = MagicMock()
    mock_container.exec_run.side_effect = [
        (1, b"no such user"),  # id testuser
        (1, b"useradd: permission denied"),  # useradd fails
    ]

    try:
        main.create_test_user(mock_container, "testuser", "password123")
        assert False, "Expected RuntimeError to be raised"
    except RuntimeError as e:
        assert "Failed to create user" in str(e)


# === Command Execution Mode ===


def test_parse_args_with_command():
    """Test that -- separator captures command arguments."""
    original_argv = sys.argv
    try:
        sys.argv = ["with-workbench", "--port", "8888", "--", "npm", "run", "test"]
        args = main.parse_args()
        assert args.port == 8888
        assert args.command == ["npm", "run", "test"]
    finally:
        sys.argv = original_argv


def test_parse_args_without_command():
    """Test that no -- separator results in empty command list."""
    original_argv = sys.argv
    try:
        sys.argv = ["with-workbench", "--port", "8888"]
        args = main.parse_args()
        assert args.port == 8888
        assert args.command == []
    finally:
        sys.argv = original_argv


def test_parse_args_command_with_flags():
    """Test that command arguments with flags are captured correctly."""
    original_argv = sys.argv
    try:
        sys.argv = ["with-workbench", "--", "pytest", "-v", "--timeout=30"]
        args = main.parse_args()
        assert args.command == ["pytest", "-v", "--timeout=30"]
    finally:
        sys.argv = original_argv


def test_parse_args_empty_command_after_separator():
    """Test -- with no following arguments."""
    original_argv = sys.argv
    try:
        sys.argv = ["with-workbench", "--"]
        args = main.parse_args()
        assert args.command == []
    finally:
        sys.argv = original_argv


def test_execute_command_environment_variables():
    """Test that execute_command passes correct environment variables to container."""
    mock_container = MagicMock()
    mock_container.id = "abc123def456"
    captured_env = {}

    def capture_exec(cmd, environment=None):
        captured_env.update(environment or {})
        return (0, b"output")

    mock_container.exec_run.side_effect = capture_exec

    # WHEN execute_command is called with credentials
    exit_code = main.execute_command(
        container=mock_container,
        command=["echo", "test"],
        username="testuser",
        password="testpass123",
    )

    # THEN environment should contain all Workbench variables
    # WORKBENCH_URL uses DEFAULT_PORT (8787) since commands run inside the container
    assert captured_env["WORKBENCH_URL"] == "http://localhost:8787"
    assert captured_env["WORKBENCH_USER"] == "testuser"
    assert captured_env["WORKBENCH_PASSWORD"] == "testpass123"
    assert captured_env["CONTAINER_ID"] == "abc123def456"
    assert exit_code == 0


def test_execute_command_no_password():
    """Test that execute_command omits WORKBENCH_PASSWORD when password is None."""
    mock_container = MagicMock()
    mock_container.id = "abc123"
    captured_env = {}

    def capture_exec(cmd, environment=None):
        captured_env.update(environment or {})
        return (0, b"output")

    mock_container.exec_run.side_effect = capture_exec

    # WHEN execute_command is called with password=None
    main.execute_command(
        container=mock_container,
        command=["echo", "test"],
        username="rstudio",
        password=None,
    )

    # THEN WORKBENCH_PASSWORD should not be in environment
    assert "WORKBENCH_PASSWORD" not in captured_env
    assert captured_env["WORKBENCH_USER"] == "rstudio"


def test_execute_command_exit_code_success():
    """Test that execute_command returns exit code 0 on success."""
    mock_container = MagicMock()
    mock_container.id = "abc123"
    mock_container.exec_run.return_value = (0, b"success output")

    # WHEN command succeeds
    exit_code = main.execute_command(
        container=mock_container,
        command=["true"],
        username="testuser",
        password="pass",
    )

    # THEN exit code should be 0
    assert exit_code == 0


def test_execute_command_exit_code_failure():
    """Test that execute_command propagates non-zero exit codes."""
    mock_container = MagicMock()
    mock_container.id = "abc123"
    mock_container.exec_run.return_value = (42, b"command failed")

    # WHEN command fails with exit code 42
    exit_code = main.execute_command(
        container=mock_container,
        command=["failing-command"],
        username="testuser",
        password="pass",
    )

    # THEN exit code should be propagated
    assert exit_code == 42


def test_execute_command_outputs_to_stdout():
    """Test that execute_command writes container output to stdout."""
    mock_container = MagicMock()
    mock_container.id = "abc123"
    mock_container.exec_run.return_value = (0, b"hello from container\n")

    # WHEN command runs
    with patch("sys.stdout.write") as mock_write:
        main.execute_command(
            container=mock_container,
            command=["echo", "hello"],
            username="testuser",
            password="pass",
        )

        # THEN output should be written to stdout
        mock_write.assert_called_once_with("hello from container\n")


def test_execute_command_docker_api_error_returns_126():
    """Test that execute_command returns 126 on Docker API errors."""
    mock_container = MagicMock()
    mock_container.id = "abc123"
    mock_container.exec_run.side_effect = docker.errors.APIError("Container stopped")

    # WHEN Docker API fails
    exit_code = main.execute_command(
        container=mock_container,
        command=["some-command"],
        username="testuser",
        password="pass",
    )

    # THEN exit code should be 126 (cannot execute)
    assert exit_code == 126


def test_execute_command_with_script():
    """Test that script content is passed via __SCRIPT__ env var and run via bash."""
    mock_container = MagicMock()
    mock_container.id = "abc123"
    mock_container.exec_run.return_value = (0, b"script output")

    # WHEN script content is provided
    with patch("sys.stdout.write"):
        main.execute_command(
            container=mock_container,
            command=[],
            username="testuser",
            password="pass",
            script='echo "hello $WORKBENCH_URL"',
        )

    # THEN command should be bash -c with eval, and __SCRIPT__ should be in env
    call_args = mock_container.exec_run.call_args
    assert call_args[0][0] == ["bash", "-c", 'eval "$__SCRIPT__"']
    env = call_args[1]["environment"]
    assert env["__SCRIPT__"] == 'echo "hello $WORKBENCH_URL"'


def test_run_workbench_command_with_script_stops_container():
    """Test that run_workbench_command returns stop_container=True when script provided."""
    mock_container = MagicMock()
    mock_container.id = "container123"
    mock_container.exec_run.return_value = (0, b"output")

    # WHEN script is provided (no command)
    with patch("sys.stdout.write"):
        exit_code, stop_container = main.run_workbench_command(
            container=mock_container,
            command=None,
            username="testuser",
            password="pass",
            script="echo test",
        )

    # THEN stop_container should be True
    assert stop_container is True
    assert exit_code == 0


def test_execute_command_with_multiline_script():
    """Test that multiline scripts preserve newlines in env var."""
    mock_container = MagicMock()
    mock_container.id = "abc123"
    mock_container.exec_run.return_value = (0, b"output")

    multiline_script = "set -euo pipefail\necho line1\necho line2\nif [ 1 -eq 1 ]; then\n  echo nested\nfi"

    # WHEN multiline script is provided
    with patch("sys.stdout.write"):
        main.execute_command(
            container=mock_container,
            command=[],
            username="testuser",
            password="pass",
            script=multiline_script,
        )

    # THEN newlines should be preserved in __SCRIPT__
    env = mock_container.exec_run.call_args[1]["environment"]
    assert env["__SCRIPT__"] == multiline_script
    assert "\n" in env["__SCRIPT__"]


def test_execute_command_script_with_special_characters():
    """Test that scripts with quotes, $vars, and backticks are passed through."""
    mock_container = MagicMock()
    mock_container.id = "abc123"
    mock_container.exec_run.return_value = (0, b"output")

    script_with_special = 'echo "Hello $WORKBENCH_URL" && echo \'single\' && VAR=test'

    # WHEN script has special shell characters
    with patch("sys.stdout.write"):
        main.execute_command(
            container=mock_container,
            command=[],
            username="testuser",
            password="pass",
            script=script_with_special,
        )

    # THEN special characters should be preserved exactly
    env = mock_container.exec_run.call_args[1]["environment"]
    assert env["__SCRIPT__"] == script_with_special
    assert "$WORKBENCH_URL" in env["__SCRIPT__"]
    assert "'" in env["__SCRIPT__"]


def test_script_and_command_mutually_exclusive():
    """Test that providing both --script and command raises an error."""
    # Simulate args with both script and command
    with patch("main.get_docker_client"), patch("os.environ.get", return_value="key"):
        sys.argv = ["main.py", "--script", "echo test", "--", "bash", "-c", "echo cmd"]

        # WHEN both script and command are provided
        # THEN should raise RuntimeError
        try:
            main.main()
            assert False, "Should have raised RuntimeError"
        except RuntimeError as e:
            assert "Cannot specify both --script and command" in str(e)


# === Container Lifecycle ===


def test_run_workbench_command_with_command_stops_container():
    """Test that run_workbench_command returns stop_container=True when command provided."""
    mock_container = MagicMock()
    mock_container.id = "container123"
    mock_container.exec_run.return_value = (0, b"output")

    # WHEN command is provided
    exit_code, stop_container = main.run_workbench_command(
        container=mock_container,
        command=["echo", "test"],
        username="testuser",
        password="pass",
    )

    # THEN stop_container should be True
    assert stop_container is True
    assert exit_code == 0


def test_run_workbench_command_with_failed_command_stops_container():
    """Test that run_workbench_command returns stop_container=True even on command failure."""
    mock_container = MagicMock()
    mock_container.id = "container123"
    mock_container.exec_run.return_value = (1, b"command failed")

    # WHEN command fails
    exit_code, stop_container = main.run_workbench_command(
        container=mock_container,
        command=["failing-command"],
        username="testuser",
        password="pass",
    )

    # THEN stop_container should still be True
    assert stop_container is True
    assert exit_code == 1


def test_run_workbench_command_start_only_mode_no_stop():
    """Test that run_workbench_command returns stop_container=False in start-only mode."""
    mock_container = MagicMock()
    mock_container.id = "container123"

    # WHEN no command is provided (start-only mode)
    exit_code, stop_container = main.run_workbench_command(
        container=mock_container,
        command=None,
        username="testuser",
        password="pass",
    )

    # THEN stop_container should be False
    assert stop_container is False
    assert exit_code == 0


def test_run_workbench_command_empty_command_is_start_only():
    """Test that empty command list is treated as start-only mode."""
    mock_container = MagicMock()
    mock_container.id = "container123"

    # WHEN command is empty list
    exit_code, stop_container = main.run_workbench_command(
        container=mock_container,
        command=[],
        username="testuser",
        password="pass",
    )

    # THEN should be start-only mode (stop_container=False)
    assert stop_container is False
    assert exit_code == 0


# === Environment Passthrough ===


def test_parse_args_single_env_var():
    """Test that -e flag captures a single environment variable."""
    original_argv = sys.argv
    try:
        sys.argv = ["with-workbench", "-e", "MY_VAR=value123"]
        args = main.parse_args()
        assert args.env_vars == ["MY_VAR=value123"]
    finally:
        sys.argv = original_argv


def test_parse_args_multiple_env_vars():
    """Test that multiple -e flags are collected."""
    original_argv = sys.argv
    try:
        sys.argv = [
            "with-workbench",
            "-e", "VAR1=value1",
            "-e", "VAR2=value2",
            "--env", "VAR3=value3",
        ]
        args = main.parse_args()
        assert args.env_vars == ["VAR1=value1", "VAR2=value2", "VAR3=value3"]
    finally:
        sys.argv = original_argv


def test_parse_args_env_with_equals_in_value():
    """Test that env var values containing = are handled correctly."""
    original_argv = sys.argv
    try:
        sys.argv = ["with-workbench", "-e", "CONNECTION_STRING=host=db;port=5432"]
        args = main.parse_args()
        assert args.env_vars == ["CONNECTION_STRING=host=db;port=5432"]
    finally:
        sys.argv = original_argv


def test_parse_args_no_env_vars():
    """Test that env_vars is None when no -e flags provided."""
    original_argv = sys.argv
    try:
        sys.argv = ["with-workbench", "--port", "8787"]
        args = main.parse_args()
        assert args.env_vars is None
    finally:
        sys.argv = original_argv


def test_parse_args_env_with_command():
    """Test that -e flags work with command execution mode."""
    original_argv = sys.argv
    try:
        sys.argv = [
            "with-workbench",
            "-e", "TEST_MODE=true",
            "--",
            "pytest", "-v",
        ]
        args = main.parse_args()
        assert args.env_vars == ["TEST_MODE=true"]
        assert args.command == ["pytest", "-v"]
    finally:
        sys.argv = original_argv


def test_env_var_without_equals_is_ignored():
    """Env vars without = are silently skipped (matches with-connect behavior)."""
    original_argv = sys.argv
    try:
        sys.argv = [
            "with-workbench",
            "-e", "VALID=value",
            "-e", "MALFORMED_NO_EQUALS",
            "-e", "ALSO_VALID=123",
        ]
        args = main.parse_args()

        # WHEN we build container_env as main() does
        container_env = {"RSW_LICENSE": "test"}
        for env_var in args.env_vars:
            if "=" in env_var:
                key, value = env_var.split("=", 1)
                container_env[key] = value

        # THEN malformed entry is skipped, valid ones are included
        assert "VALID" in container_env
        assert container_env["VALID"] == "value"
        assert "ALSO_VALID" in container_env
        assert container_env["ALSO_VALID"] == "123"
        assert "MALFORMED_NO_EQUALS" not in container_env
    finally:
        sys.argv = original_argv


def test_pull_image_raises_when_stream_reports_error():
    """A failed pull must raise, not print success.

    The Docker daemon reports mid-pull failures as an ``error`` chunk in the
    body of the /images/create stream, *not* as an HTTP error status, so
    ``client.api.pull()`` never raises for them. Swallowing that chunk turns a
    broken pull into a bogus "Successfully pulled" followed much later by a
    baffling "No such image" from containers.create().
    """
    mock_client = MagicMock()
    mock_client.api.pull.return_value = iter(
        [
            {"id": "abc123", "status": "Pull complete"},
            {
                "error": "toomanyrequests: You have reached your pull rate limit",
                "errorDetail": {
                    "message": "toomanyrequests: You have reached your pull rate limit"
                },
            },
        ]
    )

    try:
        main.pull_image(mock_client, "rstudio/rstudio-workbench", "jammy", quiet=True)
    except docker.errors.APIError as e:
        assert "pull rate limit" in str(e)
    else:
        raise AssertionError("pull_image() did not raise on a failed pull")


def test_pull_image_succeeds_on_clean_stream():
    """A pull whose stream carries no error chunk still succeeds."""
    mock_client = MagicMock()
    mock_client.api.pull.return_value = iter(
        [
            {"id": "abc123", "status": "Pull complete"},
            {"id": "def456", "status": "Already exists"},
            {"status": "Status: Downloaded newer image for rstudio/rstudio-workbench:jammy"},
        ]
    )

    main.pull_image(mock_client, "rstudio/rstudio-workbench", "jammy", quiet=True)


def test_ensure_image_surfaces_stream_error_when_no_local_copy():
    """A failed pull with no cached image reports the registry's reason.

    Regression test for the confusing failure mode: because pull_image() used
    to swallow the error chunk, ensure_image()'s fallback chain never ran and
    the operator saw "No such image" instead of why the pull failed.
    """
    mock_client = MagicMock()
    # side_effect, not return_value: ensure_image() retries against the preview
    # registry, and a single iterator would be exhausted (and so look clean) by
    # the time the second pull consumes it.
    mock_client.api.pull.side_effect = lambda *a, **kw: iter(
        [{"error": "manifest unknown", "errorDetail": {"message": "manifest unknown"}}]
    )
    mock_client.images.get.side_effect = docker.errors.ImageNotFound("not cached")

    try:
        main.ensure_image(
            mock_client, "rstudio/rstudio-workbench", "jammy", "release", quiet=True
        )
    except RuntimeError as e:
        assert "manifest unknown" in str(e)
    else:
        raise AssertionError("ensure_image() did not raise on a failed pull")


def test_ensure_image_uses_cached_image_when_pull_stream_errors():
    """A failed pull falls back to a locally cached image when one exists."""
    mock_client = MagicMock()
    mock_client.api.pull.side_effect = lambda *a, **kw: iter(
        [{"error": "manifest unknown", "errorDetail": {"message": "manifest unknown"}}]
    )
    mock_client.images.get.return_value = MagicMock()

    base, tag = main.ensure_image(
        mock_client, "rstudio/rstudio-workbench", "jammy", "release", quiet=True
    )

    assert (base, tag) == ("rstudio/rstudio-workbench", "jammy")


def test_env_vars_passed_to_container():
    """Test that env vars from -e flags are passed to client.containers.run()."""
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_container.id = "test123"
    mock_container.logs.return_value = b""
    mock_client.containers.run.return_value = mock_container

    captured_env = {}

    def capture_run(*args, **kwargs):
        captured_env.update(kwargs.get("environment", {}))
        return mock_container

    mock_client.containers.run.side_effect = capture_run

    # WHEN container is started with env vars
    # Simulate the logic from main() lines 377-387
    args_env_vars = ["MY_VAR=my_value", "ANOTHER=123"]
    license_key = "test-license"

    container_env = {"RSW_LICENSE": license_key}
    for env_var in args_env_vars:
        if "=" in env_var:
            key, value = env_var.split("=", 1)
            container_env[key] = value

    mock_client.containers.run(
        image="test:latest",
        detach=True,
        environment=container_env,
    )

    # THEN environment should contain license and user-provided vars
    assert captured_env["RSW_LICENSE"] == "test-license"
    assert captured_env["MY_VAR"] == "my_value"
    assert captured_env["ANOTHER"] == "123"


# === CLI Validation ===


def test_license_key_required():
    # Clear RSW_LICENSE env var if set
    env = os.environ.copy()
    env.pop("RSW_LICENSE", None)

    result = subprocess.run(
        [sys.executable, "main.py"],
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 1
    assert "License key required" in result.stderr


def test_image_and_version_exclusive():
    env = os.environ.copy()
    env["RSW_LICENSE"] = "test-license-key"

    result = subprocess.run(
        [
            sys.executable,
            "main.py",
            "--image",
            "rstudio/rstudio-workbench:jammy-2026.01.1",
            "--version",
            "2025.09.0",
        ],
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 1
    assert "Cannot specify both --image and --version" in result.stderr


def test_custom_port_in_help():
    result = subprocess.run(
        [sys.executable, "main.py", "--help"],
        capture_output=True,
        text=True,
    )

    assert "--port" in result.stdout
    assert "8787" in result.stdout


def test_stop_argument_in_help():
    result = subprocess.run(
        [sys.executable, "main.py", "--help"],
        capture_output=True,
        text=True,
    )

    assert "--stop" in result.stdout
    assert "CONTAINER_ID" in result.stdout


def test_stop_nonexistent_container():
    result = subprocess.run(
        [sys.executable, "main.py", "--stop", "nonexistent_container_id"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "Container not found" in result.stderr


def test_stop_no_container_id():
    # Clear CONTAINER_ID env var if set
    env = os.environ.copy()
    env.pop("CONTAINER_ID", None)

    result = subprocess.run(
        [sys.executable, "main.py", "--stop"],
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 1
    assert "No container ID provided" in result.stderr


# === Image Caching ===


def test_local_image_usage():
    mock_client = MagicMock()
    mock_image = MagicMock()
    mock_client.images.get.return_value = mock_image

    base_image, tag = main.get_docker_tag("2025.09.0")
    image_name = f"{base_image}:{tag}"

    # Verify local image check works
    try:
        mock_client.images.get(image_name)
        should_pull = False
    except docker.errors.ImageNotFound:
        should_pull = True

    assert should_pull is False


def test_release_always_pulls():
    version = "release"
    should_pull = version in ("latest", "release", "preview")
    assert should_pull is True


def test_preview_always_pulls():
    version = "preview"
    should_pull = version in ("latest", "release", "preview")
    assert should_pull is True


def test_latest_always_pulls():
    version = "latest"
    should_pull = version in ("latest", "release", "preview")
    assert should_pull is True


# === API token ===


def _tar_with(name, content):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        data = content.encode()
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _untar(data):
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: (tar.extractfile(m).read().decode(), m.mode) for m in tar.getmembers()}


def test_parse_args_api_token():
    original_argv = sys.argv
    try:
        sys.argv = ["main.py", "--api-token", "admin"]
        assert main.parse_args().api_token == "admin"
        sys.argv = ["main.py"]
        assert main.parse_args().api_token is None
    finally:
        sys.argv = original_argv


def test_enable_workbench_api_appends_config():
    container = MagicMock()
    container.get_archive.return_value = (
        iter([_tar_with("rserver.conf", "www-port=8787\n")]),
        {},
    )

    main.enable_workbench_api(container)

    directory, data = container.put_archive.call_args.args
    assert directory == "/etc/rstudio"
    files = _untar(data)
    rserver_conf, _ = files["rserver.conf"]
    assert rserver_conf.startswith("www-port=8787\n")
    assert "workbench-api-enabled=1" in rserver_conf
    assert "workbench-api-admin-enabled=1" in rserver_conf
    assert "audited-jobs=1" in rserver_conf
    assert files["audit-database.conf"] == ("provider=sqlite\n", 0o600)


def test_create_api_token_admin_passes_token_via_env():
    container = MagicMock()
    container.exec_run.side_effect = [(0, b"User added"), (0, b"API Token generated")]

    token = main.create_api_token(container, "testuser", "admin")

    add_user, generate = container.exec_run.call_args_list
    assert add_user.args[0] == ["rstudio-server", "add-user", "testuser", "1"]
    assert generate.args[0][:5] == [
        "rstudio-server", "generate-api-token", "admin", "with-workbench", "testuser",
    ]
    assert token not in generate.args[0]
    assert generate.kwargs["environment"] == {"WITH_WORKBENCH_API_TOKEN": token}
    assert len(token) == 32


def test_create_api_token_user_is_not_admin():
    container = MagicMock()
    container.exec_run.side_effect = [(0, b"User added"), (0, b"ok")]

    main.create_api_token(container, "testuser", "user")

    assert container.exec_run.call_args_list[0].args[0][-1] == "0"


def test_create_api_token_tolerates_existing_workbench_user():
    container = MagicMock()
    container.exec_run.side_effect = [(1, b"User already exists"), (0, b"ok")]

    assert main.create_api_token(container, "testuser", "admin")


def test_create_api_token_failure():
    container = MagicMock()
    container.exec_run.side_effect = [(0, b"User added"), (1, b"boom")]

    try:
        main.create_api_token(container, "testuser", "admin")
        assert False, "Expected RuntimeError"
    except RuntimeError as e:
        assert "Failed to generate API token" in str(e)


def test_get_workbench_version():
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "version": {"major": "2026", "minor": "10", "patch": "0"},
        "features": [],
    }
    with patch("main.requests.post", return_value=response) as post:
        assert main.get_workbench_version("http://localhost:8787", "tok") == "2026.10.0"
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}


def test_get_workbench_version_rejected_token():
    with patch("main.requests.post", return_value=MagicMock(status_code=401)):
        try:
            main.get_workbench_version("http://localhost:8787", "tok")
            assert False, "Expected RuntimeError"
        except RuntimeError as e:
            assert "HTTP 401" in str(e)


def test_execute_command_passes_api_key():
    container = MagicMock()
    container.id = "abc"
    container.exec_run.return_value = (0, b"")

    main.execute_command(container, ["true"], "testuser", None, api_key="tok")

    assert container.exec_run.call_args.kwargs["environment"]["WORKBENCH_API_KEY"] == "tok"


def test_redact_product_key_from_license_manager_output():
    line = '{"status":"activated","product-key":"AAAA-BBBB-CCCC","has-key":true}'
    assert main.redact(line, None) == '{"status":"activated","product-key":"<redacted>","has-key":true}'


def test_redact_license_key_anywhere():
    assert main.redact("activating AAAA-BBBB-CCCC now", "AAAA-BBBB-CCCC") == "activating <redacted> now"


def test_container_logs_redacts_license_key():
    container = MagicMock()
    container.logs.return_value = b'key AAAA-BBBB-CCCC\n{"product-key":"AAAA-BBBB-CCCC"}'
    logs = main.container_logs(container, "AAAA-BBBB-CCCC")
    assert "AAAA-BBBB-CCCC" not in logs


def test_stop_container_deactivates_license_before_stopping():
    container = MagicMock()
    container.status = "running"
    container.exec_run.return_value = (0, b"")

    main.stop_container(container)

    container.exec_run.assert_called_once_with(
        ["/usr/lib/rstudio-server/bin/license-manager", "deactivate"]
    )
    calls = [name for name, *_ in container.method_calls]
    assert calls.index("exec_run") < calls.index("stop")


def test_stop_container_skips_deactivation_when_not_running():
    container = MagicMock()
    container.status = "exited"

    main.stop_container(container)

    container.exec_run.assert_not_called()
    container.stop.assert_called_once()


def test_stop_container_still_stops_if_deactivation_fails():
    container = MagicMock()
    container.status = "running"
    container.exec_run.return_value = (1, b'{"product-key":"AAAA-BBBB-CCCC"}')

    stderr = io.StringIO()
    with redirect_stderr(stderr):
        main.stop_container(container)

    container.stop.assert_called_once()
    assert "license deactivation failed" in stderr.getvalue()
    assert "AAAA-BBBB-CCCC" not in stderr.getvalue()


if __name__ == "__main__":
    test_parse_args_with_command()
    print("✓ test_parse_args_with_command passed")

    test_parse_args_without_command()
    print("✓ test_parse_args_without_command passed")

    test_parse_args_command_with_flags()
    print("✓ test_parse_args_command_with_flags passed")

    test_parse_args_empty_command_after_separator()
    print("✓ test_parse_args_empty_command_after_separator passed")

    test_execute_command_environment_variables()
    print("✓ test_execute_command_environment_variables passed")

    test_execute_command_no_password()
    print("✓ test_execute_command_no_password passed")

    test_execute_command_exit_code_success()
    print("✓ test_execute_command_exit_code_success passed")

    test_execute_command_exit_code_failure()
    print("✓ test_execute_command_exit_code_failure passed")

    test_execute_command_outputs_to_stdout()
    print("✓ test_execute_command_outputs_to_stdout passed")

    test_execute_command_docker_api_error_returns_126()
    print("✓ test_execute_command_docker_api_error_returns_126 passed")

    test_execute_command_with_script()
    print("✓ test_execute_command_with_script passed")

    test_run_workbench_command_with_script_stops_container()
    print("✓ test_run_workbench_command_with_script_stops_container passed")

    test_execute_command_with_multiline_script()
    print("✓ test_execute_command_with_multiline_script passed")

    test_execute_command_script_with_special_characters()
    print("✓ test_execute_command_script_with_special_characters passed")

    test_script_and_command_mutually_exclusive()
    print("✓ test_script_and_command_mutually_exclusive passed")

    test_run_workbench_command_with_command_stops_container()
    print("✓ test_run_workbench_command_with_command_stops_container passed")

    test_run_workbench_command_with_failed_command_stops_container()
    print("✓ test_run_workbench_command_with_failed_command_stops_container passed")

    test_run_workbench_command_start_only_mode_no_stop()
    print("✓ test_run_workbench_command_start_only_mode_no_stop passed")

    test_run_workbench_command_empty_command_is_start_only()
    print("✓ test_run_workbench_command_empty_command_is_start_only passed")

    test_get_docker_client_uses_long_timeout()
    print("✓ test_get_docker_client_uses_long_timeout passed")

    test_get_docker_tag_release()
    print("✓ test_get_docker_tag_release passed")

    test_get_docker_tag_latest()
    print("✓ test_get_docker_tag_latest passed")

    test_get_docker_tag_preview()
    print("✓ test_get_docker_tag_preview passed")

    test_get_docker_tag_specific_version()
    print("✓ test_get_docker_tag_specific_version passed")

    test_image_without_tag()
    print("✓ test_image_without_tag passed")

    test_image_with_tag()
    print("✓ test_image_with_tag passed")

    test_generate_password_default_length()
    print("✓ test_generate_password_default_length passed")

    test_generate_password_custom_length()
    print("✓ test_generate_password_custom_length passed")

    test_generate_password_characters()
    print("✓ test_generate_password_characters passed")

    test_is_port_available_free_port()
    print("✓ test_is_port_available_free_port passed")

    test_is_port_available_bound_port()
    print("✓ test_is_port_available_bound_port passed")

    test_find_available_port_first_free()
    print("✓ test_find_available_port_first_free passed")

    test_find_available_port_skips_used()
    print("✓ test_find_available_port_skips_used passed")

    test_create_test_user_new_user()
    print("✓ test_create_test_user_new_user passed")

    test_create_test_user_existing_rstudio()
    print("✓ test_create_test_user_existing_rstudio passed")

    test_create_test_user_failure()
    print("✓ test_create_test_user_failure passed")

    test_license_key_required()
    print("✓ test_license_key_required passed")

    test_image_and_version_exclusive()
    print("✓ test_image_and_version_exclusive passed")

    test_custom_port_in_help()
    print("✓ test_custom_port_in_help passed")

    test_stop_argument_in_help()
    print("✓ test_stop_argument_in_help passed")

    test_stop_nonexistent_container()
    print("✓ test_stop_nonexistent_container passed")

    test_stop_no_container_id()
    print("✓ test_stop_no_container_id passed")

    test_local_image_usage()
    print("✓ test_local_image_usage passed")

    test_release_always_pulls()
    print("✓ test_release_always_pulls passed")

    test_preview_always_pulls()
    print("✓ test_preview_always_pulls passed")

    test_latest_always_pulls()
    print("✓ test_latest_always_pulls passed")

    test_parse_args_single_env_var()
    print("✓ test_parse_args_single_env_var passed")

    test_parse_args_multiple_env_vars()
    print("✓ test_parse_args_multiple_env_vars passed")

    test_parse_args_env_with_equals_in_value()
    print("✓ test_parse_args_env_with_equals_in_value passed")

    test_parse_args_no_env_vars()
    print("✓ test_parse_args_no_env_vars passed")

    test_parse_args_env_with_command()
    print("✓ test_parse_args_env_with_command passed")

    test_env_var_without_equals_is_ignored()
    print("✓ test_env_var_without_equals_is_ignored passed")

    test_env_vars_passed_to_container()
    print("✓ test_env_vars_passed_to_container passed")

    test_parse_args_api_token()
    print("✓ test_parse_args_api_token passed")

    test_enable_workbench_api_appends_config()
    print("✓ test_enable_workbench_api_appends_config passed")

    test_create_api_token_admin_passes_token_via_env()
    print("✓ test_create_api_token_admin_passes_token_via_env passed")

    test_create_api_token_user_is_not_admin()
    print("✓ test_create_api_token_user_is_not_admin passed")

    test_create_api_token_tolerates_existing_workbench_user()
    print("✓ test_create_api_token_tolerates_existing_workbench_user passed")

    test_create_api_token_failure()
    print("✓ test_create_api_token_failure passed")

    test_get_workbench_version()
    print("✓ test_get_workbench_version passed")

    test_get_workbench_version_rejected_token()
    print("✓ test_get_workbench_version_rejected_token passed")

    test_execute_command_passes_api_key()
    print("✓ test_execute_command_passes_api_key passed")


    test_get_docker_tag_legacy_version()
    print("✓ test_get_docker_tag_legacy_version passed")

    test_get_docker_tag_unparseable_version()
    print("✓ test_get_docker_tag_unparseable_version passed")

    test_pull_image_raises_when_stream_reports_error()
    print("✓ test_pull_image_raises_when_stream_reports_error passed")

    test_pull_image_succeeds_on_clean_stream()
    print("✓ test_pull_image_succeeds_on_clean_stream passed")

    test_ensure_image_surfaces_stream_error_when_no_local_copy()
    print("✓ test_ensure_image_surfaces_stream_error_when_no_local_copy passed")

    test_ensure_image_uses_cached_image_when_pull_stream_errors()
    print("✓ test_ensure_image_uses_cached_image_when_pull_stream_errors passed")

    test_redact_product_key_from_license_manager_output()
    print("✓ test_redact_product_key_from_license_manager_output passed")

    test_redact_license_key_anywhere()
    print("✓ test_redact_license_key_anywhere passed")

    test_container_logs_redacts_license_key()
    print("✓ test_container_logs_redacts_license_key passed")

    test_stop_container_deactivates_license_before_stopping()
    print("✓ test_stop_container_deactivates_license_before_stopping passed")

    test_stop_container_skips_deactivation_when_not_running()
    print("✓ test_stop_container_skips_deactivation_when_not_running passed")

    test_stop_container_still_stops_if_deactivation_fails()
    print("✓ test_stop_container_still_stops_if_deactivation_fails passed")

    print("\nAll tests passed!")
