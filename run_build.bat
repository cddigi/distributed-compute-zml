@echo off
cd /d "F:\Dev\distributed-compute-zml"
bazel build --config=release --config=cuda //worker:worker 2>&1 > build_output.txt
echo Exit code: %ERRORLEVEL% >> build_output.txt
