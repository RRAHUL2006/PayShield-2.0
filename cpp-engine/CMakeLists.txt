cmake_minimum_required(VERSION 3.20)
project(payshield_core LANGUAGES CXX VERSION 2.0.0)
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
if(NOT MSVC)
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

add_library(payshield_core INTERFACE)
target_include_directories(payshield_core INTERFACE include)

add_executable(payment-core src/main.cpp)
target_link_libraries(payment-core PRIVATE payshield_core)

enable_testing()
find_package(Threads REQUIRED)
add_executable(payshield-tests tests/test_main.cpp)
target_link_libraries(payshield-tests PRIVATE payshield_core Threads::Threads)
add_test(NAME payshield_unit COMMAND payshield-tests)

install(TARGETS payment-core RUNTIME DESTINATION bin)
