# 仅为实验目标生成带观测点的翻译单元，生产库仍使用原始源码。
find_package(Python3 COMPONENTS Interpreter REQUIRED)
set(base "${PROJECT_SOURCE_DIR}")
set(out "${CMAKE_CURRENT_BINARY_DIR}")
set(probes "${out}/FeedThread.cpp" "${out}/BookThread.cpp"
           "${out}/WriterThread.cpp" "${out}/Publisher.cpp")
add_custom_command(OUTPUT ${probes}
  COMMAND "${Python3_EXECUTABLE}" benchmarks/latency/generate.py "${out}"
  WORKING_DIRECTORY "${base}"
  DEPENDS generate.py Probe.h ../e2e/Publisher.cpp
          "${base}/src/Threads/FeedThread.cpp" "${base}/src/Threads/BookThread.cpp"
          "${base}/src/Threads/WriterThread.cpp" VERBATIM)
add_executable(qbook_latency_timing Timing.cpp)
target_link_libraries(qbook_latency_timing PRIVATE Threads::Threads)
add_executable(qbook_latency_component Component.cpp ../e2e/MarketGenerator.cpp)
target_link_libraries(qbook_latency_component PRIVATE qbook_pipeline qbook_core qbook_protocol)
set(latency_sources Trace.cpp ${probes}
  ../e2e/MarketGenerator.cpp ../e2e/ServiceTrial.cpp ../e2e/Validate.cpp
  "${base}/src/Service.cpp" "${base}/src/ParquetWriter.cpp"
  "${base}/src/detail/OutputStreams.cpp" "${base}/src/detail/RunDirectory.cpp")
add_executable(qbook_latency ${latency_sources})
add_executable(qbook_transport ${latency_sources} ../transport/Receiver.cpp ../transport/Native.cpp)
target_compile_definitions(qbook_transport PRIVATE QBOOK_TRANSPORT)
foreach(t qbook_latency qbook_transport)
  target_compile_definitions(${t} PRIVATE QBOOK_E2E_PROBES)
  target_link_libraries(${t} PRIVATE qbook_pipeline qbook_metrics
    qbook_benchmark_readback qbook_yaml qbook_logging)
endforeach()
foreach(t qbook_latency qbook_transport qbook_latency_component qbook_latency_timing)
  target_include_directories(${t} PRIVATE . .. ../e2e "${base}/tests" "${base}/src" "${base}/src/Threads")
  target_compile_options(${t} PRIVATE -Wall -Wextra -Wpedantic)
endforeach()
