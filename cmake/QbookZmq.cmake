# 仅在构建目录应用本地补丁。第三方原件与历史实验始终使用上游 4.3.5 快照。
if(QBOOK_STOCK_ZMQ_EXPERIMENT)
  # 旧实验脚本会在临时工程中自行修改 libzmq。禁止将该路径用于正式服务。
  if(NOT QBOOK_BUILD_BENCHMARKS OR BUILD_TESTING)
    message(FATAL_ERROR "原版库选项仅供 scripts/build-zmq.sh 使用")
  endif()
  add_subdirectory(third_party/libzmq EXCLUDE_FROM_ALL)
else()
  find_program(QBOOK_PATCH_EXECUTABLE patch REQUIRED)
  set(_patch "${CMAKE_CURRENT_LIST_DIR}/libzmq-4.3.5-qbook-v3.patch")
  set(_upstream "${PROJECT_SOURCE_DIR}/third_party/libzmq")
  set(_source "${PROJECT_BINARY_DIR}/_deps/qbook-zmq-src")
  set(_stage "${PROJECT_BINARY_DIR}/_deps/qbook-zmq-staging")
  set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_patch}")
  file(STRINGS "${_patch}" _headers REGEX "^--- a/")
  foreach(_header IN LISTS _headers)
    string(REPLACE "--- a/" "" _file "${_header}")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_upstream}/${_file}")
  endforeach()
  file(REMOVE_RECURSE "${_stage}")
  file(COPY "${_upstream}/" DESTINATION "${_stage}")
  execute_process(COMMAND "${QBOOK_PATCH_EXECUTABLE}" --batch --forward --fuzz=0
                  -p1 -i "${_patch}" WORKING_DIRECTORY "${_stage}"
                  COMMAND_ERROR_IS_FATAL ANY OUTPUT_QUIET)
  execute_process(COMMAND "${CMAKE_COMMAND}" -E copy_directory_if_different
                  "${_stage}" "${_source}" COMMAND_ERROR_IS_FATAL ANY)
  file(REMOVE_RECURSE "${_stage}")
  add_subdirectory("${_source}" third_party/libzmq EXCLUDE_FROM_ALL)
  # 独立 SONAME 防止操作系统的原版 libzmq 意外替换带有私有选项的库。
  set_target_properties(libzmq PROPERTIES OUTPUT_NAME qbook_zmq)
endif()
