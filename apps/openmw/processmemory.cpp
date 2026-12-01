#include "processmemory.hpp"

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <psapi.h>
#endif

namespace OMW
{
    bool getProcessMemory(std::size_t& committedBytes, std::size_t& residentBytes)
    {
#ifdef _WIN32
        PROCESS_MEMORY_COUNTERS_EX counters{};
        counters.cb = sizeof(counters);
        if (!K32GetProcessMemoryInfo(
                GetCurrentProcess(), reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&counters), sizeof(counters)))
            return false;
        committedBytes = counters.PrivateUsage;
        residentBytes = counters.WorkingSetSize;
        return true;
#else
        committedBytes = 0;
        residentBytes = 0;
        return false;
#endif
    }
}
