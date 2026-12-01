#ifndef OPENMW_PROCESSMEMORY_H
#define OPENMW_PROCESSMEMORY_H

#include <cstddef>

namespace OMW
{
    /// How much memory this process has reserved (its commit: what the system has promised it, in RAM or the page
    /// file) and how much of that is in RAM now, in bytes, for the performance log. False where the system can't say
    /// (only Windows is asked).
    bool getProcessMemory(std::size_t& committedBytes, std::size_t& residentBytes);
}

#endif
