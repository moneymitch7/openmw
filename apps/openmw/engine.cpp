#include "engine.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <cstdint>
#include <cerrno>
#include <chrono>
#include <fstream>
#include <future>
#include <iomanip>
#include <sstream>
#include <system_error>

#include <osg/BlendFunc>
#include <osg/BufferObject>
#include <osg/ContextData>
#include <osg/GLExtensions>
#include <osg/Geometry>
#include <osg/GraphicsThread>
#include <osg/Stats>
#include <osg/Texture>
#include <osg/Texture2D>
#include <osg/Timer>
#include <osgDB/ReaderWriter>
#include <osgDB/Registry>
#include <osgViewer/Renderer>
#include <osgViewer/ViewerEventHandlers>

#include <SDL.h>

#include <glm/vec2.hpp>

#include <components/debug/debuglog.hpp>
#include <components/lua/luastate.hpp>
#include <components/debug/gldebug.hpp>

#include <components/misc/framestats.hpp>
#include <components/misc/rng.hpp>
#include <components/misc/timeconvert.hpp>

#include <components/vfs/manager.hpp>
#include <components/vfs/registerarchives.hpp>

#include <components/sdlutil/imagetosurface.hpp>
#include <components/sdlutil/sdlgraphicswindow.hpp>
#include <components/sdlutil/sdlinputwrapper.hpp>

#include <components/resource/imagemanager.hpp>
#include <components/resource/resourcesystem.hpp>
#include <components/resource/scenemanager.hpp>
#include <components/resource/stats.hpp>

#include <components/compiler/extensions0.hpp>

#include <components/stereo/stereomanager.hpp>

#include <components/sceneutil/drawcount.hpp>
#include <components/sceneutil/glextensions.hpp>
#include <components/sceneutil/workqueue.hpp>

#include <components/files/configurationmanager.hpp>

#include <components/version/version.hpp>

#include <components/l10n/manager.hpp>

#include <components/loadinglistener/asynclistener.hpp>
#include <components/loadinglistener/loadinglistener.hpp>

#include <components/misc/frameratelimiter.hpp>
#include <components/myguiplatform/myguirendermanager.hpp>

#include <components/sceneutil/color.hpp>
#include <components/sceneutil/depth.hpp>
#include <components/sceneutil/screencapture.hpp>
#include <components/sceneutil/unrefqueue.hpp>
#include <components/sceneutil/util.hpp>

#include <components/shader/shadermanager.hpp>

#include <components/settings/shadermanager.hpp>
#include <components/settings/values.hpp>

#include "mwinput/inputmanagerimp.hpp"

#include "mwgui/windowmanagerimp.hpp"

#include "mwlua/luamanagerimp.hpp"
#include "mwlua/worker.hpp"

#include "mwscript/interpretercontext.hpp"
#include "mwscript/scriptmanagerimp.hpp"

#include "mwsound/constants.hpp"
#include "mwsound/soundmanagerimp.hpp"

#include "mwworld/cell.hpp"
#include "mwworld/cellstore.hpp"
#include "mwworld/class.hpp"
#include "mwworld/datetimemanager.hpp"
#include "mwworld/worldimp.hpp"

#include "mwrender/fxtimings.hpp"
#include "mwrender/vismask.hpp"

#include "mwclass/classes.hpp"

#include "mwdialogue/dialoguemanagerimp.hpp"
#include "mwdialogue/journalimp.hpp"
#include "mwdialogue/scripttest.hpp"

#include "mwmechanics/actorutil.hpp"
#include "mwmechanics/mechanicsmanagerimp.hpp"

#include "mwstate/statemanagerimp.hpp"

#include "processmemory.hpp"
#include "profile.hpp"

namespace
{
    // Video memory numbers for the performance log, read on the draw thread (the GL context lives there)
    // about twice a second. AMD drivers report free video memory and the free system memory the driver may page
    // textures out to (GL_ATI_meminfo); NVIDIA drivers report free video memory and how much has been evicted so far
    // (GL_NVX_gpu_memory_info). -1 when the driver reports neither. The texture object counts are OSG's: textures it
    // has live on the GPU, and released ones it still holds on to for reuse.
    struct GpuMemory
    {
        std::atomic<int> mFreeMb{ -1 };
        std::atomic<int> mOtherMb{ -1 };
        std::atomic<int> mTextureObjects{ -1 };
        std::atomic<int> mOrphanedTextureObjects{ -1 };
        // OSG's own count of what it has put on the GPU: textures and vertex/index buffers, in MB
        std::atomic<int> mTexturePoolMb{ -1 };
        std::atomic<int> mBufferPoolMb{ -1 };
        std::atomic<int> mBufferObjects{ -1 };
    };
    GpuMemory sGpuMemory;

    // Lua's memory, read at the start of each frame while the Lua state is idle (between its collection and the
    // frame's scripts), for the performance log
    std::atomic<std::uint64_t> sLuaMemoryBytes{ 0 };

    // Set by the main thread when the player arrives in a new area: the draw thread then frees every graphics object
    // OSG has been told to delete (normally it frees a few milliseconds' worth a frame), and once more 10 seconds later
    // when the caches have let go of the area left behind, logging what each pass freed. A test of whether video memory
    // that keeps growing over a session is held by OSG or by the driver.
    std::atomic<bool> sGlFlushRequested{ false };

    // OSG keeps its GPU object managers in a map keyed by type_info pointers. On Windows each DLL has its own type_info
    // for a class, so osg::get<T>() from here finds nothing and adds an empty manager of its own; the real ones (made
    // inside OSG's DLL) are found by type instead.
    struct ContextDataAccess : osg::ContextData
    {
        template <class T>
        static T* find(unsigned int contextId)
        {
            osg::ContextData* data = osg::getContextData(contextId);
            if (data == nullptr)
                return nullptr;
            ManagerMap& managers = data->*(&ContextDataAccess::_managerMap);
            T* ours = nullptr;
            for (auto& [type, manager] : managers)
                if (T* found = dynamic_cast<T*>(manager.get()))
                {
                    if (type != &typeid(T))
                        return found;
                    ours = found;
                }
            return ours;
        }
    };

    class GpuMemoryProbe : public osg::GraphicsOperation
    {
    public:
        GpuMemoryProbe()
            : osg::Referenced(true)
            , osg::GraphicsOperation("GpuMemoryProbe", true)
        {
        }

        void operator()(osg::GraphicsContext* context) override
        {
            if (context == nullptr || context->getState() == nullptr)
                return;
            const unsigned int contextId = context->getState()->getContextID();
            const osg::Timer* timer = osg::Timer::instance();
            const double now = timer->time_s();
            if (sGlFlushRequested.exchange(false))
            {
                flush(contextId, "after arriving");
                mSecondFlushAt = now + 10.0;
            }
            else if (mSecondFlushAt > 0 && now >= mSecondFlushAt)
            {
                mSecondFlushAt = 0;
                flush(contextId, "10 s after arriving");
            }
            if (mFrames++ % 30 != 0)
                return;
            sample(contextId);
        }

    private:
        struct Sample
        {
            int mFreeMb = -1;
            unsigned int mTextures = 0;
            unsigned int mOrphans = 0;
            std::int64_t mTextureBytes = 0;
            unsigned int mBuffers = 0;
            unsigned int mOrphanedBuffers = 0;
            std::int64_t mBufferBytes = 0;
        };

        // OSG counts pool sizes in 32 bits, which wrap past 4 GB: follow the changes instead, which are small between
        // two reads.
        static std::int64_t widen(unsigned int value, unsigned int& last, std::int64_t& total, bool& started)
        {
            if (!started)
            {
                started = true;
                total = value;
            }
            else
                total += static_cast<std::int32_t>(value - last);
            last = value;
            return total;
        }

        Sample read(unsigned int contextId)
        {
            Sample result;
            if (!mChecked)
            {
                mChecked = true;
                mAti = osg::isGLExtensionSupported(contextId, "GL_ATI_meminfo");
                mNvx = !mAti && osg::isGLExtensionSupported(contextId, "GL_NVX_gpu_memory_info");
            }
            if (mAti)
            {
                // GL_TEXTURE_FREE_MEMORY_ATI: free pool memory, largest free block, free auxiliary (system) memory,
                // largest auxiliary block, all in KB.
                GLint values[4] = { -1, -1, -1, -1 };
                glGetIntegerv(0x87FC, values);
                result.mFreeMb = values[0] >= 0 ? values[0] / 1024 : -1;
                mOtherMb = values[2] >= 0 ? values[2] / 1024 : -1;
            }
            else if (mNvx)
            {
                GLint available = -1;
                GLint evicted = -1;
                glGetIntegerv(0x9049, &available); // GL_GPU_MEMORY_INFO_CURRENT_AVAILABLE_VIDMEM_NVX, KB
                glGetIntegerv(0x904B, &evicted); // GL_GPU_MEMORY_INFO_EVICTED_MEMORY_NVX, KB
                result.mFreeMb = available >= 0 ? available / 1024 : -1;
                mOtherMb = evicted >= 0 ? evicted / 1024 : -1;
            }
            if (osg::TextureObjectManager* textures = ContextDataAccess::find<osg::TextureObjectManager>(contextId))
            {
                result.mTextures = textures->getNumberActiveTextureObjects();
                result.mOrphans = textures->getNumberOrphanedTextureObjects();
                result.mTextureBytes
                    = widen(textures->getCurrTexturePoolSize(), mLastTexturePool, mTexturePool, mTexturePoolStarted);
            }
            if (osg::GLBufferObjectManager* buffers = ContextDataAccess::find<osg::GLBufferObjectManager>(contextId))
            {
                result.mBuffers = buffers->getNumberActiveGLBufferObjects();
                result.mOrphanedBuffers = buffers->getNumberOrphanedGLBufferObjects();
                result.mBufferBytes = widen(
                    buffers->getCurrGLBufferObjectPoolSize(), mLastBufferPool, mBufferPool, mBufferPoolStarted);
            }
            return result;
        }

        void sample(unsigned int contextId)
        {
            const Sample now = read(contextId);
            sGpuMemory.mFreeMb = now.mFreeMb;
            sGpuMemory.mOtherMb = mOtherMb;
            sGpuMemory.mTextureObjects = static_cast<int>(now.mTextures);
            sGpuMemory.mOrphanedTextureObjects = static_cast<int>(now.mOrphans);
            sGpuMemory.mTexturePoolMb = static_cast<int>(now.mTextureBytes / (1024 * 1024));
            sGpuMemory.mBufferPoolMb = static_cast<int>(now.mBufferBytes / (1024 * 1024));
            sGpuMemory.mBufferObjects = static_cast<int>(now.mBuffers);
        }

        void flush(unsigned int contextId, const char* when)
        {
            const Sample before = read(contextId);
            const osg::Timer_t start = osg::Timer::instance()->tick();
            osg::flushAllDeletedGLObjects(contextId);
            const double ms = osg::Timer::instance()->delta_m(start, osg::Timer::instance()->tick());
            const Sample after = read(contextId);
            constexpr std::int64_t mb = 1024 * 1024;
            Log(Debug::Info) << "GL flush " << when << ": " << static_cast<int>(ms) << " ms, textures "
                             << before.mTextures << " -> " << after.mTextures << " (released " << before.mOrphans
                             << " -> " << after.mOrphans << ", " << before.mTextureBytes / mb << " -> "
                             << after.mTextureBytes / mb << " MB), buffers " << before.mBuffers << " -> "
                             << after.mBuffers << " (released " << before.mOrphanedBuffers << " -> "
                             << after.mOrphanedBuffers << ", " << before.mBufferBytes / mb << " -> "
                             << after.mBufferBytes / mb << " MB), free video memory " << before.mFreeMb << " -> "
                             << after.mFreeMb << " MB";
        }

        unsigned int mFrames = 0;
        bool mChecked = false;
        bool mAti = false;
        bool mNvx = false;
        int mOtherMb = -1;
        double mSecondFlushAt = 0;
        unsigned int mLastTexturePool = 0;
        std::int64_t mTexturePool = 0;
        bool mTexturePoolStarted = false;
        unsigned int mLastBufferPool = 0;
        std::int64_t mBufferPool = 0;
        bool mBufferPoolStarted = false;
    };

    // The hidden performance log ([General] performance log). Every frame's F3 profiler numbers are added up,
    // and once a second their averages, the second's worst frame and where the player is go to performance-log.csv next
    // to openmw.log. Nothing is shown on screen.
    class PerformanceLog
    {
    public:
        PerformanceLog(
            const std::filesystem::path& path, osgViewer::Viewer& viewer, Resource::ImageManager& imageManager)
            : mFile(path, std::ios::out | std::ios::trunc)
            , mViewer(viewer)
            , mImageManager(imageManager)
        {
            mFxProfilePath = path.parent_path() / "postprocess-profile.txt";
            if (!mFile.is_open())
            {
                Log(Debug::Warning) << "Failed to open the performance log " << path;
                return;
            }
            Log(Debug::Info) << "Performance log: " << path;
            enableStats();
            if (osg::GraphicsContext* context = viewer.getCamera()->getGraphicsContext())
                context->add(new GpuMemoryProbe);
            MWRender::FxTimings::setEnabled(true);
            mFile << "time,cell,x,y,menu,fps,frame ms,worst frame ms";
            for (const Column& column : mColumns)
                mFile << ',' << column.mHeading;
            mFile << ",vram free MB,vram other MB,gl textures,gl released textures,image MB,gl buffer MB,gl buffers"
                  << ",weather,next weather,weather change,game hour,ui textures,ui texture MB"
                  << ",process commit MB,process ram MB,lua MB,gl texture MB";
            mFile << '\n';
            mFile.flush();
        }

        bool isOpen() const { return mFile.is_open(); }

        void update(bool menu)
        {
            // Rendering stats arrive a few frames late, and loading screens draw several frames in one main loop
            // iteration: read every frame the stats history still holds that hasn't been read yet.
            const unsigned int frame = mViewer.getFrameStamp()->getFrameNumber();
            if (frame < sStatsDelay + sStatsHistory)
                return;
            const unsigned int last = frame - sStatsDelay;
            const unsigned int first = std::max(mLastFrame + 1, last - sStatsHistory);
            const osg::Stats& stats = *mViewer.getViewerStats();
            const osg::Stats& cameraStats = *mViewer.getCamera()->getStats();
            for (unsigned int i = first; i <= last; ++i)
            {
                double value = 0.0;
                double frameMs = 0.0;
                if (stats.getAttribute(i, "Frame duration", value))
                {
                    frameMs = value * 1000.0;
                    mFrameTime.add(frameMs);
                    mWorstFrameMs = std::max(mWorstFrameMs, frameMs);
                }
                for (Column& column : mColumns)
                    if ((column.mCamera ? cameraStats : stats).getAttribute(i, column.mAttribute, value))
                    {
                        // A time of more than a minute is the GPU's clock jumping (its timer queries come back as
                        // days now and then on some drivers), not a measurement: left out of the averages.
                        if (column.mScale != 1.0 && !(value * column.mScale < 60000.0))
                            continue;
                        column.mSum.add(value * column.mScale);
                    }
                if (frameMs >= sSlowFrameMs)
                    logSlowFrame(frameMs, i, stats, cameraStats, menu);
            }
            mLastFrame = last;

            const auto now = std::chrono::steady_clock::now();
            if (now < mNext)
                return;
            mNext = now + std::chrono::seconds(1);

            // Closing the F3 or F4 pages switches some of these off again.
            enableStats();

            mFile << Misc::timeToString(std::chrono::system_clock::now(), "%H:%M:%S") << ',';
            const MWWorld::Ptr player = MWMechanics::getPlayer();
            if (!player.isEmpty() && player.isInCell())
            {
                std::string cell(player.getCell()->getCell()->getDescription());
                std::replace(cell.begin(), cell.end(), ',', ' ');
                std::replace(cell.begin(), cell.end(), '"', '\'');
                const osg::Vec3f pos = player.getRefData().getPosition().asVec3();
                mFile << '"' << cell << "\"," << static_cast<int>(pos.x()) << ',' << static_cast<int>(pos.y());
            }
            else
                mFile << ",,";

            const double frameMs = mFrameTime.take();
            mFile << ',' << (menu ? 1 : 0) << std::fixed << std::setprecision(2) << ','
                  << (frameMs > 0 ? 1000.0 / frameMs : -1.0) << ',' << frameMs << ',' << mWorstFrameMs;
            mWorstFrameMs = 0.0;
            for (Column& column : mColumns)
                mFile << ',' << std::setprecision(column.mScale == 1.0 ? 0 : 2) << column.mSum.take();
            mFile << ',' << sGpuMemory.mFreeMb.load() << ',' << sGpuMemory.mOtherMb.load() << ','
                  << sGpuMemory.mTextureObjects.load() << ',' << sGpuMemory.mOrphanedTextureObjects.load() << ','
                  << imageMb() << ',' << sGpuMemory.mBufferPoolMb.load() << ',' << sGpuMemory.mBufferObjects.load();
            // The weather (its number: 0 clear ... 4 rain, 5 thunderstorm, ... 9 blizzard), the one it is changing to
            // (-1 for none) and how far along the change is, which weather-driven post-processing shaders follow.
            if (MWBase::World* world = MWBase::Environment::get().getWorld(); world != nullptr && !player.isEmpty())
                mFile << ',' << world->getCurrentWeatherScriptId() << ',' << world->getNextWeatherScriptId() << ','
                      << std::setprecision(2) << world->getWeatherTransition() << ','
                      << world->getTimeStamp().getHour();
            else
                mFile << ",,,,";
            // Every picture the UI and Lua scripts have shown so far (kept until the game closes), to tell them
            // apart from the rest of the video memory in use.
            std::size_t uiTextures = 0;
            std::size_t uiBytes = 0;
            if (auto* renderManager
                = dynamic_cast<MyGUIPlatform::RenderManager*>(MyGUI::RenderManager::getInstancePtr()))
                renderManager->getTextureUsage(uiTextures, uiBytes);
            mFile << ',' << uiTextures << ',' << uiBytes / (1024 * 1024);
            // The game's own memory: what it has reserved (RAM or page file: Task Manager's "Commit size") and what of
            // it is in RAM now, and how much of that is Lua's. A reserve that keeps growing over a session while the
            // rest holds steady is memory the game takes and never gives back.
            std::size_t committed = 0;
            std::size_t resident = 0;
            if (OMW::getProcessMemory(committed, resident))
                mFile << ',' << committed / (1024 * 1024) << ',' << resident / (1024 * 1024);
            else
                mFile << ",,";
            mFile << ',' << sLuaMemoryBytes.load(std::memory_order_relaxed) / (1024 * 1024);
            mFile << ',' << sGpuMemory.mTexturePoolMb.load();
            mFile << '\n';
            mFile.flush();

            if (++mSeconds % 5 == 0)
                writeFxProfile(menu);
        }

    private:
        // A stutter while playing: what that one frame spent its time on (the timed parts over 5 ms), and where the
        // player was, so single hitches can be told apart from the per-second averages in the CSV.
        static constexpr double sSlowFrameMs = 150.0;

        void logSlowFrame(
            double frameMs, unsigned int frame, const osg::Stats& stats, const osg::Stats& cameraStats, bool menu)
        {
            std::ostringstream parts;
            parts << std::fixed << std::setprecision(0);
            for (const Column& column : mColumns)
            {
                double value = 0.0;
                if (column.mScale == 1.0
                    || !(column.mCamera ? cameraStats : stats).getAttribute(frame, column.mAttribute, value))
                    continue;
                value *= column.mScale;
                if (value >= 5.0)
                    parts << ", " << column.mHeading << ' ' << value;
            }
            std::string where;
            const MWWorld::Ptr player = MWMechanics::getPlayer();
            if (!player.isEmpty() && player.isInCell())
                where = " in " + std::string(player.getCell()->getCell()->getDescription());
            Log(Debug::Warning) << "Slow frame: " << static_cast<int>(frameMs) << " ms" << where
                                << (menu ? " (a menu is open)" : "")
                                << (parts.str().empty() ? std::string(", none of the timed parts over 5 ms")
                                                        : parts.str());
        }

        // Every 5 seconds: each post-processing shader's GPU time over those seconds, slowest first.
        void writeFxProfile(bool menu)
        {
            const std::vector<MWRender::FxTimings::Entry> entries = MWRender::FxTimings::take();
            std::ofstream out(mFxProfilePath, std::ios::out | std::ios::trunc);
            if (!out.is_open())
                return;
            out << "OpenMW post-processing GPU time per shader (averages over the last ~5 seconds, rewritten every 5 "
                   "seconds)\n";
            const MWWorld::Ptr player = MWMechanics::getPlayer();
            if (!player.isEmpty() && player.isInCell())
                out << "Player in " << player.getCell()->getCell()->getDescription() << (menu ? " (menu open)" : "")
                    << '\n';
            out << "\n   avg ms  worst ms  frames  shader\n";
            double total = 0.0;
            for (const MWRender::FxTimings::Entry& entry : entries)
            {
                out << std::fixed << std::setprecision(2) << std::setw(9) << entry.mAverageMs << std::setw(10)
                    << entry.mWorstMs << std::setw(8) << entry.mFrames << "  " << entry.mTechnique << '\n';
                total += entry.mAverageMs;
            }
            out << "\n"
                << std::fixed << std::setprecision(2) << std::setw(9) << total
                << "  total (shaders in the chain that ran; timed every 4th frame)\n";
        }

        std::filesystem::path mFxProfilePath;
        unsigned int mSeconds = 0;

        static constexpr unsigned int sStatsDelay = 4;
        static constexpr unsigned int sStatsHistory = 20;

        struct Sum
        {
            double mTotal = 0.0;
            unsigned int mCount = 0;

            void add(double value)
            {
                mTotal += value;
                ++mCount;
            }

            // The average since the last call, or -1 when nothing was recorded.
            double take()
            {
                const double average = mCount > 0 ? mTotal / mCount : -1.0;
                *this = Sum();
                return average;
            }
        };

        struct Column
        {
            const char* mHeading;
            const char* mAttribute;
            bool mCamera = false;
            double mScale = 1000.0;
            Sum mSum{};
        };

        void enableStats()
        {
            osg::Stats& stats = *mViewer.getViewerStats();
            stats.collectStats("frame_rate", true);
            stats.collectStats("resource", true);
            osg::Stats& cameraStats = *mViewer.getCamera()->getStats();
            cameraStats.collectStats("rendering", true);
            cameraStats.collectStats("gpu", true);
        }

        std::ofstream mFile;
        osgViewer::Viewer& mViewer;
        Resource::ImageManager& mImageManager;
        std::chrono::steady_clock::time_point mNext;
        unsigned int mLastFrame = 0;
        Sum mFrameTime;
        double mWorstFrameMs = 0.0;

        // The textures loaded (OSG's own GPU pool counters stay at 0 with OpenMW's texture handling).
        long long imageMb() const { return static_cast<long long>(mImageManager.getLoadedBytes() / (1024 * 1024)); }
        std::array<Column, 45> mColumns{ {
            { "input", "input_time_taken" },
            { "sound", "sound_time_taken" },
            { "luasync", "luasyncupdate_time_taken" },
            { "state", "state_time_taken" },
            { "script", "script_time_taken" },
            { "mech", "mechanics_time_taken" },
            { "phys", "physics_time_taken" },
            { "phys async", "physicsworker_time_taken" },
            { "world", "world_time_taken" },
            { "gui", "gui_time_taken" },
            { "focus", "focusobject_time_taken" },
            { "lua", "lua_time_taken" },
            { "cull", "Cull traversal time taken", true },
            { "cull shadows", "cullshadows_time_taken" },
            { "cull shadow bounds", "cullshadowbounds_time_taken" },
            { "cull water", "cullwater_time_taken" },
            { "cull occluders", "culloccluders_time_taken" },
            { "cull light lists", "culllightlists_time_taken" },
            { "light lists", "Cull Light Lists", false, 1.0 },
            { "draw", "Draw traversal time taken", true },
            { "gpu", "GPU draw time taken", true },
            { "occlusion tested", "Occlusion Tested", false, 1.0 },
            { "occlusion culled", "Occlusion Culled", false, 1.0 },
            // What the draws are, from one frame in ten (components/sceneutil/drawcount.hpp)
            { "draws land", "Draws Land", false, 1.0 },
            { "draws distant objects", "Draws Distant Objects", false, 1.0 },
            { "draws nearby merged", "Draws Nearby Merged", false, 1.0 },
            { "draws objects", "Draws Objects", false, 1.0 },
            { "draws actors", "Draws Actors", false, 1.0 },
            { "draws grass", "Draws Grass", false, 1.0 },
            { "draws other", "Draws Other", false, 1.0 },
            { "draws shadow maps", "Draws Shadow Maps", false, 1.0 },
            { "draws reflection", "Draws Reflection", false, 1.0 },
            { "draws other passes", "Draws Other Passes", false, 1.0 },
            // What the resource caches hold, to tell a growing cache from memory held elsewhere.
            { "cached images", "Image Count", false, 1.0 },
            { "cached nodes", "Node Count", false, 1.0 },
            { "terrain chunks", "Terrain Chunk Count", false, 1.0 },
            { "terrain textures", "Terrain Texture Count", false, 1.0 },
            { "object chunks", "Object Chunk Count", false, 1.0 },
            // what the chunks hold: vertex and index data in MB and how many distinct textures (shared ones once)
            { "object chunk MB", "Object Chunk MB", false, 1.0 },
            { "object chunk textures", "Object Chunk Textures", false, 1.0 },
            { "terrain chunk MB", "Terrain Chunk MB", false, 1.0 },
            { "terrain chunk textures", "Terrain Chunk Textures", false, 1.0 },
            { "groundcover chunks", "Groundcover Chunk Count", false, 1.0 },
            { "preloaded cells", "CellPreloader Count", false, 1.0 },
            { "unref queue", "UnrefQueue", false, 1.0 },
        } };
    };

    void checkSDLError(int ret)
    {
        if (ret != 0)
            Log(Debug::Error) << "SDL error: " << SDL_GetError();
    }

    osg::ref_ptr<osg::Texture2D> readLogoTexture(const std::filesystem::path& path)
    {
        std::ifstream stream(path, std::ios_base::in | std::ios_base::binary);
        if (stream.fail())
        {
            Log(Debug::Error) << "Error: Failed to open " << path;
            return nullptr;
        }

        osgDB::ReaderWriter* reader = osgDB::Registry::instance()->getReaderWriterForExtension("png");
        if (reader == nullptr)
        {
            Log(Debug::Error) << "Error: Failed to read " << path << ", no png readerwriter found";
            return nullptr;
        }

        osgDB::ReaderWriter::ReadResult result = reader->readImage(stream);
        if (!result.success())
        {
            Log(Debug::Error) << "Error: Failed to read " << path << ": " << result.message() << " code "
                              << result.status();
            return nullptr;
        }

        osg::ref_ptr<osg::Texture2D> texture = new osg::Texture2D(result.getImage());
        texture->setFilter(osg::Texture::MIN_FILTER, osg::Texture::LINEAR_MIPMAP_LINEAR);
        texture->setFilter(osg::Texture::MAG_FILTER, osg::Texture::LINEAR);
        texture->setWrap(osg::Texture::WRAP_S, osg::Texture::CLAMP_TO_EDGE);
        texture->setWrap(osg::Texture::WRAP_T, osg::Texture::CLAMP_TO_EDGE);
        texture->setResizeNonPowerOfTwoHint(false);

        return texture;
    }

    // Shown instead of the logo when its files fail to load, so that the window is not left blank.
    osg::ref_ptr<osg::Texture2D> createSadFaceTexture()
    {
        // The rows go from the bottom up.
        constexpr unsigned char sadFace[]
            = { 0xff, 0x00, 0x00, 0xff, 0x00, 0xff, 0xff, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff, 0x00, 0x00, 0xff };

        osg::ref_ptr<osg::Image> image = new osg::Image;
        image->allocateImage(4, 4, 1, GL_RED, GL_UNSIGNED_BYTE);
        std::copy(std::begin(sadFace), std::end(sadFace), image->data());

        osg::ref_ptr<osg::Texture2D> texture = new osg::Texture2D(image);
        texture->setFilter(osg::Texture::MIN_FILTER, osg::Texture::NEAREST);
        texture->setFilter(osg::Texture::MAG_FILTER, osg::Texture::NEAREST);
        texture->setWrap(osg::Texture::WRAP_S, osg::Texture::CLAMP_TO_EDGE);
        texture->setWrap(osg::Texture::WRAP_T, osg::Texture::CLAMP_TO_EDGE);

        return texture;
    }

    // The logo quads are centered in clip space, which spans from -1 to 1, so the logo takes a quarter of the shorter
    // side of the window. The shader keeps it square.
    constexpr float sLogoSize = 0.5f;

    osg::ref_ptr<osg::Geometry> createLogoQuad(osg::Texture2D* texture)
    {
        osg::ref_ptr<osg::Geometry> quad = osg::createTexturedQuadGeometry(
            osg::Vec3f(-sLogoSize / 2, -sLogoSize / 2, 0), osg::Vec3f(sLogoSize, 0, 0), osg::Vec3f(0, sLogoSize, 0));
        quad->getOrCreateStateSet()->setTextureAttribute(0, texture);

        return quad;
    }

    // Center of the star in the texture coordinates of star.png.
    constexpr glm::vec2 sStarCenter(0.6122f, 0.4926f);
    constexpr double sStarTurnDuration = 2.4;
    constexpr std::chrono::milliseconds sFrameDuration{ 10 };

    class KeepAliveListener final : public Loading::Listener
    {
    public:
        void increaseProgress(std::size_t /*increase*/) override { mProgressed = true; }

        // Returns whether there was any progress since the last call.
        bool takeProgress() { return mProgressed.exchange(false); }

    private:
        std::atomic<bool> mProgressed{ false };
    };

    // The game data is not available while the VFS is being initialized, so the screen is limited to the logo
    // stored outside of the VFS.
    class StartupScreen
    {
    public:
        StartupScreen(osgViewer::Viewer& viewer, SDL_Window* window, const std::filesystem::path& resDir)
            : mViewer(viewer)
            , mWindow(window)
        {
            mCamera = new osg::Camera;
            mCamera->setReferenceFrame(osg::Transform::ABSOLUTE_RF);
            mCamera->setProjectionMatrix(osg::Matrix::identity());
            mCamera->setViewMatrix(osg::Matrix::identity());
            mCamera->setClearColor(osg::Vec4f(0, 0, 0, 1));
            mCamera->setRenderOrder(osg::Camera::POST_RENDER);
            mCamera->setCullingActive(false);

            Shader::ShaderManager shaderManager;
            shaderManager.setShaderPath(resDir / "shaders");

            osg::StateSet* stateSet = mCamera->getOrCreateStateSet();
            // The aspect ratio is changed in place when the window is resized, so a frame has to be drawn before the
            // next one starts.
            stateSet->setDataVariance(osg::Object::DYNAMIC);
            stateSet->setAttributeAndModes(shaderManager.getProgram("logo"));
            stateSet->addUniform(new osg::Uniform("logo", 0));
            mAspectRatio = new osg::Uniform("aspectRatio", 1.f);
            stateSet->addUniform(mAspectRatio);
            // Only the star turns.
            stateSet->addUniform(new osg::Uniform("turnSpeed", 0.f));
            stateSet->setMode(GL_DEPTH_TEST, osg::StateAttribute::OFF);
            stateSet->setAttributeAndModes(new osg::BlendFunc);

            osg::ref_ptr<osg::Texture2D> moon = readLogoTexture(resDir / "logo" / "moon.png");
            osg::ref_ptr<osg::Texture2D> star = readLogoTexture(resDir / "logo" / "star.png");
            if (moon != nullptr && star != nullptr)
            {
                osg::ref_ptr<osg::Geometry> starQuad = createLogoQuad(star);
                osg::StateSet* starStateSet = starQuad->getOrCreateStateSet();
                const glm::vec2 turnCenter = (sStarCenter - 0.5f) * sLogoSize;
                starStateSet->addUniform(new osg::Uniform("turnCenter", osg::Vec2f(turnCenter.x, turnCenter.y)));
                starStateSet->addUniform(
                    new osg::Uniform("turnSpeed", static_cast<float>(-2 * osg::PI / sStarTurnDuration)));

                mCamera->addChild(createLogoQuad(moon));
                mCamera->addChild(starQuad);
            }
            else
                mCamera->addChild(createLogoQuad(createSadFaceTexture()));

            int width = 0;
            int height = 0;
            SDL_GL_GetDrawableSize(mWindow, &width, &height);
            setSize(width, height);

            mViewer.getSceneData()->asGroup()->addChild(mCamera);
        }

        ~StartupScreen() { mViewer.getSceneData()->asGroup()->removeChild(mCamera); }

        // Keeps the window responding while the function is running in another thread and reporting its progress to the
        // given listener.
        template <class Function>
        void showWhile(Function&& function)
        {
            KeepAliveListener listener;
            std::future<void> future
                = std::async(std::launch::async, std::forward<Function>(function), std::ref(listener));
            while (future.wait_for(sFrameDuration) != std::future_status::ready)
            {
                // The events are only pumped while the function makes progress, so that the OS still sees the window as
                // frozen if the function gets stuck.
                if (listener.takeProgress())
                    SDL_PumpEvents();

                draw();
            }

            future.get();
        }

    private:
        void setSize(int width, int height)
        {
            mWidth = width;
            mHeight = height;

            mCamera->setViewport(0, 0, width, height);
            mAspectRatio->set(static_cast<float>(width) / height);
        }

        void draw()
        {
            // The window events are left to be handled once the input is set up, so the viewport of the main camera
            // does not follow the window yet.
            int width = 0;
            int height = 0;
            SDL_GL_GetDrawableSize(mWindow, &width, &height);
            if (width > 0 && height > 0 && (width != mWidth || height != mHeight))
                setSize(width, height);

            // Moves the frame time the shaders animate the logo by, but leaves the simulation time to Engine::go().
            mViewer.advance(mViewer.getFrameStamp()->getSimulationTime());
            mViewer.renderingTraversals();
        }

        osgViewer::Viewer& mViewer;
        SDL_Window* mWindow;
        int mWidth = 0;
        int mHeight = 0;
        osg::ref_ptr<osg::Camera> mCamera;
        osg::ref_ptr<osg::Uniform> mAspectRatio;
    };

    void initStatsHandler(Resource::Profiler& profiler)
    {
        const osg::Vec4f textColor(1.f, 1.f, 1.f, 1.f);
        const osg::Vec4f barColor(1.f, 1.f, 1.f, 1.f);
        const float multiplier = 1000;
        const bool average = true;
        const bool averageInInverseSpace = false;
        const float maxValue = 10000;

        OMW::forEachUserStatsValue([&](const OMW::UserStats& v) {
            profiler.addUserStatsLine(v.mLabel, textColor, barColor, v.mTaken, multiplier, average,
                averageInInverseSpace, v.mBegin, v.mEnd, maxValue);
        });
        // the forEachUserStatsValue loop is "run" at compile time, hence the settings manager is not available.
        // Unconditionnally add the async physics stats, and then remove it at runtime if necessary
        if (Settings::physics().mAsyncNumThreads == 0)
            profiler.removeUserStatsLine(" -Async");
    }

    struct ScreenCaptureMessageBox
    {
        void operator()(std::string filePath) const
        {
            if (filePath.empty())
            {
                MWBase::Environment::get().getWindowManager()->scheduleMessageBox(
                    "#{OMWEngine:ScreenshotFailed}", MWGui::ShowInDialogueMode_Never);

                return;
            }

            auto l10n = MWBase::Environment::get().getL10nManager()->getContext("OMWEngine");
            std::string message = l10n->formatMessage("ScreenshotMade", { "file" }, { L10n::toUnicode(filePath) });

            MWBase::Environment::get().getWindowManager()->scheduleMessageBox(
                std::move(message), MWGui::ShowInDialogueMode_Never);
        }
    };

    struct IgnoreString
    {
        void operator()(std::string) const {}
    };

    class IdentifyOpenGLOperation : public osg::GraphicsOperation
    {
    public:
        IdentifyOpenGLOperation()
            : GraphicsOperation("IdentifyOpenGLOperation", false)
        {
        }

        void operator()(osg::GraphicsContext* graphicsContext) override
        {
            Log(Debug::Info) << "OpenGL Vendor: " << glGetString(GL_VENDOR);
            Log(Debug::Info) << "OpenGL Renderer: " << glGetString(GL_RENDERER);
            Log(Debug::Info) << "OpenGL Version: " << glGetString(GL_VERSION);
            glGetIntegerv(GL_MAX_TEXTURE_IMAGE_UNITS, &mMaxTextureImageUnits);
        }

        int getMaxTextureImageUnits() const
        {
            if (mMaxTextureImageUnits == 0)
                throw std::logic_error("mMaxTextureImageUnits is not initialized");
            return mMaxTextureImageUnits;
        }

    private:
        int mMaxTextureImageUnits = 0;
    };

    class OsgFrameStats final : public Misc::FrameStats
    {
    public:
        explicit OsgFrameStats(osg::ref_ptr<osg::Stats> stats)
            : mStats(std::move(stats))
        {
        }

        bool collectStats(const std::string& category) const override { return mStats->collectStats(category); }

        void setAttribute(unsigned int frameNumber, const std::string& name, double value) override
        {
            mStats->setAttribute(frameNumber, name, value);
        }

    private:
        osg::ref_ptr<osg::Stats> mStats;
    };

    void reportStats(unsigned frameNumber, osgViewer::Viewer& viewer, std::ostream& stream)
    {
        viewer.getViewerStats()->report(stream, frameNumber);
        osgViewer::Viewer::Cameras cameras;
        viewer.getCameras(cameras);
        for (osg::Camera* camera : cameras)
            camera->getStats()->report(stream, frameNumber);
    }
}

void OMW::Engine::executeLocalScripts()
{
    MWWorld::LocalScripts& localScripts = mWorld->getLocalScripts();

    localScripts.startIteration();
    std::pair<ESM::RefId, MWWorld::Ptr> script;
    while (localScripts.getNext(script))
    {
        MWScript::InterpreterContext interpreterContext(&script.second.getRefData().getLocals(), script.second);
        mScriptManager->run(script.first, interpreterContext);
    }
}

bool OMW::Engine::frame(unsigned frameNumber, float frametime)
{
    const osg::Timer* const timer = osg::Timer::instance();
    // Viewer stats times are relative to the viewer start tick, so express it on the clock the subsystems use
    const Misc::FrameClock::time_point statsEpoch = Misc::FrameClock::now()
        - std::chrono::duration_cast<Misc::FrameClock::duration>(
            std::chrono::duration<double>(timer->delta_s(mViewer->getStartTick(), timer->tick())));
    osg::Stats* const stats = mViewer->getViewerStats();
    Misc::FrameStats& frameStats = *mFrameStats;

    mEnvironment.setFrameDuration(frametime);

    try
    {
        // Stop the background GC started at the previous frame's end.
        // Input handling can run Lua (the menu key does), so the state
        // must not be collected from this point on.
        mLuaWorker->finishGc();
        sLuaMemoryBytes.store(mLuaManager->getMemoryUsage(), std::memory_order_relaxed);

        // update input
        {
            ScopedProfile<UserStatsType::Input> profile(statsEpoch, frameNumber, frameStats);
            mInputManager->update(frametime, false);
        }

        // When the window is minimized, pause the game. Currently this *has* to be here to work around a MyGUI bug.
        // If we are not currently rendering, then RenderItems will not be reused resulting in a memory leak upon
        // changing widget textures (fixed in MyGUI 3.3.2), and destroyed widgets will not be deleted (not fixed yet,
        // https://github.com/MyGUI/mygui/issues/21)
        {
            ScopedProfile<UserStatsType::Sound> profile(statsEpoch, frameNumber, frameStats);

            if (!mWindowManager->isWindowVisible())
            {
                mSoundManager->pausePlayback();
                return false;
            }
            else
                mSoundManager->resumePlayback();

            // sound
            if (mUseSound)
                mSoundManager->update(frametime);
        }

        {
            ScopedProfile<UserStatsType::LuaSyncUpdate> profile(statsEpoch, frameNumber, frameStats);
            // Should be called after input manager update and before any change to the game world.
            // It applies to the game world queued changes from the previous frame.
            mLuaManager->synchronizedUpdate();
        }

        // update game state
        {
            ScopedProfile<UserStatsType::State> profile(statsEpoch, frameNumber, frameStats);
            mStateManager->update(frametime);
        }

        bool paused = mWorld->getTimeManager()->isPaused();

        {
            ScopedProfile<UserStatsType::Script> profile(statsEpoch, frameNumber, frameStats);

            if (mStateManager->getState() != MWBase::StateManager::State_NoGame)
            {
                if (!mWindowManager->containsMode(MWGui::GM_MainMenu) || !paused)
                {
                    if (mWorld->getScriptsEnabled())
                    {
                        // local scripts
                        executeLocalScripts();

                        // global scripts
                        mScriptManager->getGlobalScripts().run();
                    }

                    if (mWorld->getWorldScene().hasCellChanged())
                        sGlFlushRequested = true;
                    mWorld->getWorldScene().markCellAsUnchanged();
                }

                if (!paused)
                {
                    double hours = (frametime * mWorld->getTimeManager()->getGameTimeScale()) / 3600.0;
                    mWorld->advanceTime(hours, true);
                    mWorld->rechargeItems(frametime, true);
                }
            }
        }

        // update mechanics
        {
            ScopedProfile<UserStatsType::Mechanics> profile(statsEpoch, frameNumber, frameStats);

            if (mStateManager->getState() != MWBase::StateManager::State_NoGame)
            {
                mMechanicsManager->update(frametime, paused);
            }

            if (mStateManager->getState() == MWBase::StateManager::State_Running)
            {
                MWWorld::Ptr player = mWorld->getPlayerPtr();
                if (!paused && player.getClass().getCreatureStats(player).isDead())
                    mStateManager->endGame();
            }
        }

        // update physics
        {
            ScopedProfile<UserStatsType::Physics> profile(statsEpoch, frameNumber, frameStats);

            if (mStateManager->getState() != MWBase::StateManager::State_NoGame)
            {
                mWorld->updatePhysics(frametime, paused, statsEpoch, frameNumber, frameStats);
            }
        }

        // update world
        {
            ScopedProfile<UserStatsType::World> profile(statsEpoch, frameNumber, frameStats);

            if (mStateManager->getState() != MWBase::StateManager::State_NoGame)
            {
                mWorld->update(frametime, paused);
            }
        }

        // update GUI
        {
            ScopedProfile<UserStatsType::Gui> profile(statsEpoch, frameNumber, frameStats);
            mWindowManager->update(frametime);
        }
    }
    catch (const std::exception& e)
    {
        Log(Debug::Error) << "Error in frame: " << e.what();
    }

    const bool reportResource = stats->collectStats("resource");

    if (reportResource)
        stats->setAttribute(frameNumber, "UnrefQueue", static_cast<double>(mUnrefQueue->getSize()));

    mUnrefQueue->flush(*mWorkQueue);

    if (reportResource)
    {
        stats->setAttribute(frameNumber, "FrameNumber", frameNumber);

        mResourceSystem->reportStats(frameNumber, stats);

        stats->setAttribute(frameNumber, "WorkQueue", static_cast<double>(mWorkQueue->getNumItems()));
        stats->setAttribute(frameNumber, "WorkThread", static_cast<double>(mWorkQueue->getNumActiveThreads()));

        mMechanicsManager->reportStats(frameNumber, frameStats);
        mWorld->reportStats(frameNumber, frameStats);
        mLuaManager->reportStats(frameNumber, frameStats);

        stats->setAttribute(frameNumber, "StringRefId Count", static_cast<double>(ESM::StringRefId::totalCount()));
    }

    mStereoManager->updateSettings(Settings::camera().mNearClip, Settings::camera().mViewingDistance);

    mViewer->eventTraversal();
    mViewer->updateTraversal();

    // update focus object for GUI
    {
        ScopedProfile<UserStatsType::Focus> profile(statsEpoch, frameNumber, frameStats);
        mWorld->updateFocusObject();
    }

    // if there is a separate Lua thread, it starts the update now
    mLuaWorker->allowUpdate(statsEpoch, frameNumber, frameStats);

    mViewer->renderingTraversals();

    mLuaWorker->finishUpdate(statsEpoch, frameNumber, frameStats);

    // The Lua state is unused until the next frame starts: the worker collects
    // garbage through the frame tail and the framerate-limiter sleep.
    mLuaWorker->gc();

    return true;
}

OMW::Engine::Engine(Files::ConfigurationManager& configurationManager)
    : mWindow(nullptr)
    , mEncoding(ToUTF8::WINDOWS_1252)
    , mScreenCaptureOperation(nullptr)
    , mSelectDepthFormatOperation(new SceneUtil::SelectDepthFormatOperation())
    , mSelectColorFormatOperation(new SceneUtil::Color::SelectColorFormatOperation())
    , mStereoManager(nullptr)
    , mSkipMenu(false)
    , mUseSound(true)
    , mCompileAll(false)
    , mCompileAllDialogue(false)
    , mWarningsMode(1)
    , mScriptConsoleMode(false)
    , mActivationDistanceOverride(-1)
    , mGrab(true)
    , mExportFonts(false)
    , mRandomSeed(0)
    , mNewGame(false)
    , mCfgMgr(configurationManager)
    , mGlMaxTextureImageUnits(0)
{
    SDL_SetHint(SDL_HINT_MAC_OPENGL_ASYNC_DISPATCH, "1");
    SDL_SetHint(SDL_HINT_ACCELEROMETER_AS_JOYSTICK, "0"); // We use only gamepads

    Uint32 flags
        = SDL_INIT_VIDEO | SDL_INIT_NOPARACHUTE | SDL_INIT_GAMECONTROLLER | SDL_INIT_JOYSTICK | SDL_INIT_SENSOR;
    if (SDL_WasInit(flags) == 0)
    {
        SDL_SetMainReady();
        if (SDL_Init(flags) != 0)
        {
            throw std::runtime_error("Could not initialize SDL! " + std::string(SDL_GetError()));
        }
    }
}

OMW::Engine::~Engine()
{
    if (mScreenCaptureOperation != nullptr)
    {
        mScreenCaptureOperation->stop();
        mScreenCaptureOperation = nullptr;
    }
    mScreenCaptureHandler = nullptr;

    mMechanicsManager = nullptr;
    mDialogueManager = nullptr;
    mJournal = nullptr;
    mWindowManager = nullptr;
    mScriptManager = nullptr;
    mWorld = nullptr;
    mStereoManager = nullptr;
    mSoundManager = nullptr;
    mInputManager = nullptr;
    mStateManager = nullptr;
    mLuaWorker = nullptr;
    mLuaManager = nullptr;
    mL10nManager = nullptr;

    mScriptContext = nullptr;

    mUnrefQueue = nullptr;
    mWorkQueue = nullptr;

    mViewer = nullptr;

    mResourceSystem.reset();

    mEncoder = nullptr;

    if (mWindow)
    {
        SDL_DestroyWindow(mWindow);
        mWindow = nullptr;
    }

    SDL_Quit();

    Log(Debug::Info) << "Quitting peacefully.";
}

// Set data dir

void OMW::Engine::setDataDirs(const Files::PathContainer& dataDirs)
{
    mDataDirs = dataDirs;
    mDataDirs.insert(mDataDirs.begin(), mResDir / "vfs");
    mFileCollections = Files::Collections(mDataDirs);
}

// Add BSA archive
void OMW::Engine::addArchive(const std::string& archive)
{
    mArchives.push_back(archive);
}

// Set resource dir
void OMW::Engine::setResourceDir(const std::filesystem::path& parResDir)
{
    mResDir = parResDir;
    if (!Version::checkResourcesVersion(mResDir))
        Log(Debug::Error) << "Resources dir " << mResDir
                          << " doesn't match OpenMW binary, the game may work incorrectly.";
}

// Set start cell name
void OMW::Engine::setCell(const std::string& cellName)
{
    mCellName = cellName;
}

void OMW::Engine::addContentFile(const std::string& file)
{
    mContentFiles.push_back(file);
}

void OMW::Engine::addGroundcoverFile(const std::string& file)
{
    mGroundcoverFiles.emplace_back(file);
}

void OMW::Engine::setSkipMenu(bool skipMenu, bool newGame)
{
    mSkipMenu = skipMenu;
    mNewGame = newGame;
}

void OMW::Engine::createWindow()
{
    const int screen = Settings::video().mScreen;
    const int width = Settings::video().mResolutionX;
    const int height = Settings::video().mResolutionY;
    const Settings::WindowMode windowMode = Settings::video().mWindowMode;
    const bool windowBorder = Settings::video().mWindowBorder;
    const SDLUtil::VSyncMode vsync = Settings::video().mVsyncMode;
    unsigned antialiasing = static_cast<unsigned>(Settings::video().mAntialiasing);

    int posX = SDL_WINDOWPOS_CENTERED_DISPLAY(screen);
    int posY = SDL_WINDOWPOS_CENTERED_DISPLAY(screen);

    if (windowMode == Settings::WindowMode::Fullscreen || windowMode == Settings::WindowMode::WindowedFullscreen)
    {
        posX = SDL_WINDOWPOS_UNDEFINED_DISPLAY(screen);
        posY = SDL_WINDOWPOS_UNDEFINED_DISPLAY(screen);
    }

    Uint32 flags = SDL_WINDOW_OPENGL | SDL_WINDOW_SHOWN | SDL_WINDOW_RESIZABLE | SDL_WINDOW_ALLOW_HIGHDPI;
    if (windowMode == Settings::WindowMode::Fullscreen)
        flags |= SDL_WINDOW_FULLSCREEN;
    else if (windowMode == Settings::WindowMode::WindowedFullscreen)
        flags |= SDL_WINDOW_FULLSCREEN_DESKTOP;

    // Allows for Windows snapping features to properly work in borderless window
    SDL_SetHint("SDL_BORDERLESS_WINDOWED_STYLE", "1");
    SDL_SetHint("SDL_BORDERLESS_RESIZABLE_STYLE", "1");

    if (!windowBorder)
        flags |= SDL_WINDOW_BORDERLESS;

    SDL_SetHint(SDL_HINT_VIDEO_MINIMIZE_ON_FOCUS_LOSS, Settings::video().mMinimizeOnFocusLoss ? "1" : "0");

    checkSDLError(SDL_GL_SetAttribute(SDL_GL_RED_SIZE, 8));
    checkSDLError(SDL_GL_SetAttribute(SDL_GL_GREEN_SIZE, 8));
    checkSDLError(SDL_GL_SetAttribute(SDL_GL_BLUE_SIZE, 8));
    checkSDLError(SDL_GL_SetAttribute(SDL_GL_ALPHA_SIZE, 0));
    checkSDLError(SDL_GL_SetAttribute(SDL_GL_DEPTH_SIZE, 24));
    if (Debug::shouldDebugOpenGL())
        checkSDLError(SDL_GL_SetAttribute(SDL_GL_CONTEXT_FLAGS, SDL_GL_CONTEXT_DEBUG_FLAG));

    if (antialiasing > 0)
    {
        checkSDLError(SDL_GL_SetAttribute(SDL_GL_MULTISAMPLEBUFFERS, 1));
        checkSDLError(SDL_GL_SetAttribute(SDL_GL_MULTISAMPLESAMPLES, antialiasing));
    }

    osg::ref_ptr<SDLUtil::GraphicsWindowSDL2> graphicsWindow;
    while (!graphicsWindow || !graphicsWindow->valid())
    {
        while (!mWindow)
        {
            mWindow = SDL_CreateWindow("OpenMW", posX, posY, width, height, flags);
            if (!mWindow)
            {
                // Try with a lower AA
                if (antialiasing > 0)
                {
                    Log(Debug::Warning) << "Warning: " << antialiasing << "x antialiasing not supported, trying "
                                        << antialiasing / 2;
                    antialiasing /= 2;
                    Settings::video().mAntialiasing.set(antialiasing);
                    checkSDLError(SDL_GL_SetAttribute(SDL_GL_MULTISAMPLESAMPLES, antialiasing));
                    continue;
                }
                else
                {
                    std::stringstream error;
                    error << "Failed to create SDL window: " << SDL_GetError();
                    throw std::runtime_error(error.str());
                }
            }
        }

        // Since we use physical resolution internally, we have to create the window with scaled resolution,
        // but we can't get the scale before the window exists, so instead we have to resize aftewards.
        int w, h;
        SDL_GetWindowSize(mWindow, &w, &h);
        int dw, dh;
        SDL_GL_GetDrawableSize(mWindow, &dw, &dh);
        if (dw != w || dh != h)
        {
            SDL_SetWindowSize(mWindow, width / (dw / w), height / (dh / h));
        }

        setWindowIcon();

        osg::ref_ptr<osg::GraphicsContext::Traits> traits = new osg::GraphicsContext::Traits;
        SDL_GetWindowPosition(mWindow, &traits->x, &traits->y);
        SDL_GL_GetDrawableSize(mWindow, &traits->width, &traits->height);
        traits->windowName = SDL_GetWindowTitle(mWindow);
        traits->windowDecoration = !(SDL_GetWindowFlags(mWindow) & SDL_WINDOW_BORDERLESS);
        traits->screenNum = SDL_GetWindowDisplayIndex(mWindow);
        traits->vsync = 0;
        traits->inheritedWindowData = new SDLUtil::GraphicsWindowSDL2::WindowData(mWindow);

        graphicsWindow = new SDLUtil::GraphicsWindowSDL2(traits, vsync);
        if (!graphicsWindow->valid())
            throw std::runtime_error("Failed to create GraphicsContext");

        if (traits->samples < antialiasing)
        {
            Log(Debug::Warning) << "Warning: Framebuffer MSAA level is only " << traits->samples << "x instead of "
                                << antialiasing << "x. Trying " << antialiasing / 2 << "x instead.";
            graphicsWindow->closeImplementation();
            SDL_DestroyWindow(mWindow);
            mWindow = nullptr;
            antialiasing /= 2;
            Settings::video().mAntialiasing.set(antialiasing);
            checkSDLError(SDL_GL_SetAttribute(SDL_GL_MULTISAMPLESAMPLES, antialiasing));
            continue;
        }

        if (traits->red < 8)
            Log(Debug::Warning) << "Warning: Framebuffer only has a " << traits->red << " bit red channel.";
        if (traits->green < 8)
            Log(Debug::Warning) << "Warning: Framebuffer only has a " << traits->green << " bit green channel.";
        if (traits->blue < 8)
            Log(Debug::Warning) << "Warning: Framebuffer only has a " << traits->blue << " bit blue channel.";
        if (traits->depth < 24)
            Log(Debug::Warning) << "Warning: Framebuffer only has " << traits->depth << " bits of depth precision.";

        traits->alpha = 0; // set to 0 to stop ScreenCaptureHandler reading the alpha channel
    }

    osg::ref_ptr<osg::Camera> camera = mViewer->getCamera();
    camera->setGraphicsContext(graphicsWindow);
    camera->setViewport(0, 0, graphicsWindow->getTraits()->width, graphicsWindow->getTraits()->height);

    osg::ref_ptr<SceneUtil::OperationSequence> realizeOperations = new SceneUtil::OperationSequence(false);
    mViewer->setRealizeOperation(realizeOperations);
    osg::ref_ptr<IdentifyOpenGLOperation> identifyOp = new IdentifyOpenGLOperation();
    realizeOperations->add(identifyOp);
    realizeOperations->add(new SceneUtil::GetGLExtensionsOperation());

    if (Debug::shouldDebugOpenGL())
        realizeOperations->add(new Debug::EnableGLDebugOperation());

    realizeOperations->add(mSelectDepthFormatOperation);
    realizeOperations->add(mSelectColorFormatOperation);

    if (Stereo::getStereo())
    {
        Stereo::Settings settings;

        settings.mMultiview = Settings::stereo().mMultiview;
        settings.mAllowDisplayListsForMultiview = Settings::stereo().mAllowDisplayListsForMultiview;
        settings.mSharedShadowMaps = Settings::stereo().mSharedShadowMaps;

        if (Settings::stereo().mUseCustomView)
        {
            const osg::Vec3 leftEyeOffset(Settings::stereoView().mLeftEyeOffsetX,
                Settings::stereoView().mLeftEyeOffsetY, Settings::stereoView().mLeftEyeOffsetZ);

            const osg::Quat leftEyeOrientation(Settings::stereoView().mLeftEyeOrientationX,
                Settings::stereoView().mLeftEyeOrientationY, Settings::stereoView().mLeftEyeOrientationZ,
                Settings::stereoView().mLeftEyeOrientationW);

            const osg::Vec3 rightEyeOffset(Settings::stereoView().mRightEyeOffsetX,
                Settings::stereoView().mRightEyeOffsetY, Settings::stereoView().mRightEyeOffsetZ);

            const osg::Quat rightEyeOrientation(Settings::stereoView().mRightEyeOrientationX,
                Settings::stereoView().mRightEyeOrientationY, Settings::stereoView().mRightEyeOrientationZ,
                Settings::stereoView().mRightEyeOrientationW);

            settings.mCustomView = Stereo::CustomView{
                .mLeft = Stereo::View{
                    .pose = Stereo::Pose{
                        .position = leftEyeOffset,
                        .orientation = leftEyeOrientation,
                    },
                    .fov = Stereo::FieldOfView{
                        .angleLeft = Settings::stereoView().mLeftEyeFovLeft,
                        .angleRight = Settings::stereoView().mLeftEyeFovRight,
                        .angleUp = Settings::stereoView().mLeftEyeFovUp,
                        .angleDown = Settings::stereoView().mLeftEyeFovDown,
                    },
                },
                .mRight = Stereo::View{
                    .pose = Stereo::Pose{
                        .position = rightEyeOffset,
                        .orientation = rightEyeOrientation,
                    },
                    .fov = Stereo::FieldOfView{
                        .angleLeft = Settings::stereoView().mRightEyeFovLeft,
                        .angleRight = Settings::stereoView().mRightEyeFovRight,
                        .angleUp = Settings::stereoView().mRightEyeFovUp,
                        .angleDown = Settings::stereoView().mRightEyeFovDown,
                    },
                },
            };
        }

        if (Settings::stereo().mUseCustomEyeResolution)
            settings.mEyeResolution
                = osg::Vec2i(Settings::stereoView().mEyeResolutionX, Settings::stereoView().mEyeResolutionY);

        realizeOperations->add(new Stereo::InitializeStereoOperation(settings));
    }

    mViewer->realize();
    mGlMaxTextureImageUnits = identifyOp->getMaxTextureImageUnits();

    mViewer->getEventQueue()->getCurrentEventState()->setWindowRectangle(
        0, 0, graphicsWindow->getTraits()->width, graphicsWindow->getTraits()->height);
}

void OMW::Engine::setWindowIcon()
{
    std::ifstream windowIconStream;
    const auto windowIcon = mResDir / "openmw.png";
    windowIconStream.open(windowIcon, std::ios_base::in | std::ios_base::binary);
    if (windowIconStream.fail())
        Log(Debug::Error) << "Error: Failed to open " << windowIcon;
    osgDB::ReaderWriter* reader = osgDB::Registry::instance()->getReaderWriterForExtension("png");
    if (!reader)
    {
        Log(Debug::Error) << "Error: Failed to read window icon, no png readerwriter found";
        return;
    }
    osgDB::ReaderWriter::ReadResult result = reader->readImage(windowIconStream);
    if (!result.success())
        Log(Debug::Error) << "Error: Failed to read " << windowIcon << ": " << result.message() << " code "
                          << result.status();
    else
    {
        osg::ref_ptr<osg::Image> image = result.getImage();
        auto surface = SDLUtil::imageToSurface(image, true);
        SDL_SetWindowIcon(mWindow, surface.get());
    }
}

void OMW::Engine::prepareEngine()
{
    mStateManager = std::make_unique<MWState::StateManager>(mCfgMgr.getUserDataPath() / "saves", mContentFiles);
    mEnvironment.setStateManager(*mStateManager);

    const bool stereoEnabled = Settings::stereo().mStereoEnabled || osg::DisplaySettings::instance().get()->getStereo();
    mStereoManager = std::make_unique<Stereo::Manager>(
        mViewer, stereoEnabled, Settings::camera().mNearClip, Settings::camera().mViewingDistance);

    osg::ref_ptr<osg::Group> rootNode(new osg::Group);
    mViewer->setSceneData(rootNode);

    createWindow();

    mVFS = std::make_unique<VFS::Manager>();

    StartupScreen(*mViewer, mWindow, mResDir).showWhile([&](Loading::Listener& listener) {
        VFS::registerArchives(mVFS.get(), mFileCollections, mArchives, true, Settings::general().mIgnoredDataNames,
            &mEncoder.get()->getStatelessEncoder(), &listener);
    });

    mResourceSystem = std::make_unique<Resource::ResourceSystem>(
        mVFS.get(), Settings::cells().mCacheExpiryDelay, &mEncoder.get()->getStatelessEncoder());
    mResourceSystem->getSceneManager()->getShaderManager().setMaxTextureUnits(mGlMaxTextureImageUnits);
    mResourceSystem->getSceneManager()->setUnRefImageDataAfterApply(
        false); // keep to Off for now to allow better state sharing
    mResourceSystem->getImageManager()->setMaxTextureSize(Settings::general().mMaxTextureSize);
    mResourceSystem->getSceneManager()->setFilterSettings(Settings::general().mTextureMagFilter,
        Settings::general().mTextureMinFilter, Settings::general().mTextureMipmap,
        static_cast<float>(Settings::general().mAnisotropy));
    mEnvironment.setResourceSystem(*mResourceSystem);

    mWorkQueue = std::make_shared<SceneUtil::WorkQueue>(Settings::cells().mPreloadNumThreads);
    mUnrefQueue = std::make_unique<SceneUtil::UnrefQueue>();

    mScreenCaptureOperation = new SceneUtil::AsyncScreenCaptureOperation(mWorkQueue,
        new SceneUtil::WriteScreenshotToFileOperation(mCfgMgr.getScreenshotPath(),
            Settings::general().mScreenshotFormat,
            Settings::general().mNotifyOnSavedScreenshot ? std::function<void(std::string)>(ScreenCaptureMessageBox{})
                                                         : std::function<void(std::string)>(IgnoreString{})));

    mScreenCaptureHandler = new osgViewer::ScreenCaptureHandler(mScreenCaptureOperation);

    mViewer->addEventHandler(mScreenCaptureHandler);

    mL10nManager = std::make_unique<L10n::Manager>(mVFS.get());
    mL10nManager->setPreferredLocales(Settings::general().mPreferredLocales, Settings::general().mGmstOverridesL10n);
    mEnvironment.setL10nManager(*mL10nManager);

    mLuaManager = std::make_unique<MWLua::LuaManager>(mVFS.get(), mResDir / "lua_libs");
    mEnvironment.setLuaManager(*mLuaManager);

    // Create input and UI first to set up a bootstrapping environment for
    // showing a loading screen and keeping the window responsive while doing so

    const auto keybinderUser = mCfgMgr.getUserConfigPath() / "input_v3.xml";
    bool keybinderUserExists = std::filesystem::exists(keybinderUser);
    if (!keybinderUserExists)
    {
        const auto input2 = (mCfgMgr.getUserConfigPath() / "input_v2.xml");
        if (std::filesystem::exists(input2))
        {
            keybinderUserExists = std::filesystem::copy_file(input2, keybinderUser);
            Log(Debug::Info) << "Loading keybindings file: " << keybinderUser;
        }
    }
    else
        Log(Debug::Info) << "Loading keybindings file: " << keybinderUser;

    const auto userdefault = mCfgMgr.getUserConfigPath() / "gamecontrollerdb.txt";
    const auto localdefault = mCfgMgr.getLocalPath() / "gamecontrollerdb.txt";

    std::filesystem::path userGameControllerdb;
    if (std::filesystem::exists(userdefault))
        userGameControllerdb = userdefault;

    std::filesystem::path gameControllerdb;
    if (std::filesystem::exists(localdefault))
        gameControllerdb = localdefault;
    else if (!mCfgMgr.getGlobalPath().empty())
    {
        const auto globaldefault = mCfgMgr.getGlobalPath() / "gamecontrollerdb.txt";
        if (std::filesystem::exists(globaldefault))
            gameControllerdb = globaldefault;
    }
    // else if it doesn't exist, pass in an empty path

    // gui needs our shaders path before everything else
    mResourceSystem->getSceneManager()->setShaderPath(mResDir / "shaders");

    osg::GLExtensions& exts = SceneUtil::getGLExtensions();

#if OSG_VERSION_LESS_THAN(3, 6, 6)
    // hack fix for https://github.com/openscenegraph/OpenSceneGraph/issues/1028
    if (!osg::isGLExtensionSupported(exts.contextID, "NV_framebuffer_multisample_coverage"))
        exts.glRenderbufferStorageMultisampleCoverageNV = nullptr;
#endif

    osg::ref_ptr<osg::Group> guiRoot = new osg::Group;
    guiRoot->setName("GUI Root");
    guiRoot->setNodeMask(MWRender::Mask_GUI);
    mStereoManager->disableStereoForNode(guiRoot);
    rootNode->addChild(guiRoot);

    mWindowManager = std::make_unique<MWGui::WindowManager>(mWindow, mViewer, guiRoot, mResourceSystem.get(),
        mWorkQueue, mCfgMgr.getLogPath(), mScriptConsoleMode, mTranslationDataStorage, mEncoding, mExportFonts,
        Version::getOpenmwVersionDescription(), mCfgMgr, [viewer = mViewer.get()](bool render) {
            if (render)
            {
                viewer->eventTraversal();
                viewer->updateTraversal();
                viewer->renderingTraversals();
            }
            // at the time this function is called we are in the middle of a frame,
            // so out of order calls are necessary to get a correct frameNumber for the next frame.
            // refer to the advance() and frame() order in Engine::go()
            viewer->advance(viewer->getFrameStamp()->getSimulationTime());
        });
    mEnvironment.setWindowManager(*mWindowManager);

    auto takeScreenshot = [this] {
        mScreenCaptureHandler->setFramesToCapture(1);
        mScreenCaptureHandler->captureNextFrame(*mViewer);
    };
    mInputManager = std::make_unique<MWInput::InputManager>(mWindow,
        std::make_unique<SDLUtil::InputWrapper>(mWindow, mViewer, mGrab), takeScreenshot, keybinderUser,
        keybinderUserExists, userGameControllerdb, gameControllerdb);
    mEnvironment.setInputManager(*mInputManager);

    // Create sound system
    mSoundManager = std::make_unique<MWSound::SoundManager>(mVFS.get(), mUseSound);
    mEnvironment.setSoundManager(*mSoundManager);

    // Create the world
    mWorld = std::make_unique<MWWorld::World>(
        mResourceSystem.get(), mActivationDistanceOverride, mCellName, mCfgMgr.getUserDataPath());
    mEnvironment.setWorld(*mWorld);
    mEnvironment.setWorldModel(mWorld->getWorldModel());
    mEnvironment.setESMStore(mWorld->getStore());

    const MWWorld::Store<ESM::GameSetting>* gmst = &mWorld->getStore().get<ESM::GameSetting>();
    mL10nManager->setGmstLoader([gmst, misses = std::set<std::string, Misc::StringUtils::CiComp>()](
                                    std::string_view gmstName) mutable -> const std::string* {
        const ESM::GameSetting* res = gmst->search(gmstName);
        if (res && res->mValue.getType() == ESM::VT_String)
            return &res->mValue.getString();
        if (misses.emplace(gmstName).second)
            Log(Debug::Error) << "GMST " << gmstName << " not found";
        return nullptr;
    });

    mWindowManager->setStore(mWorld->getStore());

    // Load translation data
    mTranslationDataStorage.setEncoder(mEncoder.get());
    for (auto& mContentFile : mContentFiles)
        mTranslationDataStorage.loadTranslationData(mFileCollections, mContentFile);

    Compiler::registerExtensions(mExtensions);

    // Create script system
    mScriptContext = std::make_unique<MWScript::CompilerContext>(MWScript::CompilerContext::Type_Full);
    mScriptContext->setExtensions(&mExtensions);

    mScriptManager = std::make_unique<MWScript::ScriptManager>(mWorld->getStore(), *mScriptContext, mWarningsMode);
    mEnvironment.setScriptManager(*mScriptManager);

    // Create game mechanics system
    mMechanicsManager = std::make_unique<MWMechanics::MechanicsManager>();
    mEnvironment.setMechanicsManager(*mMechanicsManager);

    // Create dialog system
    mJournal = std::make_unique<MWDialogue::Journal>();
    mEnvironment.setJournal(*mJournal);

    mDialogueManager = std::make_unique<MWDialogue::DialogueManager>(mExtensions, mTranslationDataStorage);
    mEnvironment.setDialogueManager(*mDialogueManager);

    mLuaManager->loadPermanentStorage(mCfgMgr.getUserConfigPath());
    mLuaManager->initPreLoad();

    Loading::Listener* listener = MWBase::Environment::get().getWindowManager()->getLoadingScreen();
    Loading::AsyncListener asyncListener(*listener);
    auto dataLoading = std::async(std::launch::async,
        [&] { mWorld->loadData(mFileCollections, mContentFiles, mGroundcoverFiles, mEncoder.get(), &asyncListener); });

    if (!mSkipMenu)
    {
        std::string_view logo = Fallback::Map::getString("Movies_Company_Logo");
        if (!logo.empty())
            mWindowManager->playVideo(logo, true);
    }

    listener->loadingOn();
    listener->setProgressRange(1);
    {
        using namespace std::chrono_literals;
        while (dataLoading.wait_for(50ms) != std::future_status::ready)
        {
            asyncListener.update();
            // Keep the window responsive while the loading reports no progress
            listener->increaseProgress(0);
        }
        dataLoading.get();
    }
    mSoundManager->warmStoreSounds();
    listener->loadingOff();

    mWorld->init(mMaxRecastLogLevel, mViewer, std::move(rootNode), mWorkQueue, *mUnrefQueue);
    mEnvironment.setWorldScene(mWorld->getWorldScene());
    mWorld->setupPlayer();
    mWorld->setRandomSeed(mRandomSeed);
    mWindowManager->initUI();
    mLuaManager->initPostLoad();

    // scripts
    if (mCompileAll)
    {
        std::pair<int, int> result = mScriptManager->compileAll();
        if (result.first)
            Log(Debug::Info) << "compiled " << result.second << " of " << result.first << " scripts ("
                             << 100 * static_cast<double>(result.second) / result.first << "%)";
    }
    if (mCompileAllDialogue)
    {
        std::pair<int, int> result = MWDialogue::ScriptTest::compileAll(&mExtensions, mWarningsMode);
        if (result.first)
            Log(Debug::Info) << "compiled " << result.second << " of " << result.first << " dialogue scripts ("
                             << 100 * static_cast<double>(result.second) / result.first << "%)";
    }

    // starts a separate lua thread if "lua num threads" > 0
    mFrameStats = std::make_unique<OsgFrameStats>(mViewer->getViewerStats());
    mLuaWorker = std::make_unique<MWLua::Worker>(*mLuaManager);
}

// Initialise and enter main loop.
void OMW::Engine::go()
{
    assert(!mContentFiles.empty());

    Log(Debug::Info) << "OSG version: " << osgGetVersion();
    SDL_version sdlVersion;
    SDL_GetVersion(&sdlVersion);
    Log(Debug::Info) << "SDL version: " << (int)sdlVersion.major << "." << (int)sdlVersion.minor << "."
                     << (int)sdlVersion.patch;

    Misc::Rng::init(mRandomSeed);

    Settings::ShaderManager::get().load(mCfgMgr.getUserConfigPath() / "shaders.yaml");

    MWClass::registerClasses();

    // Create encoder
    mEncoder = std::make_unique<ToUTF8::Utf8Encoder>(mEncoding);

    // Setup viewer
    // with the performance log on, the cull visitors also count what the frame's draws are
    SceneUtil::DrawCount::installCountingCullVisitor(Settings::general().mPerformanceLog);
    mViewer = new osgViewer::Viewer;
    mViewer->getCamera()->getOrCreateStateSet()->removeAttribute(osg::StateAttribute::MATERIAL);
    SceneUtil::disableFFPStateForRenderer(static_cast<osgViewer::Renderer*>(mViewer->getCamera()->getRenderer()));
    mViewer->setReleaseContextAtEndOfFrameHint(false);

    // Do not try to outsmart the OS thread scheduler (see bug #4785).
    mViewer->setUseConfigureAffinity(false);

    mEnvironment.setFrameRateLimit(Settings::video().mFramerateLimit);

    prepareEngine();

#ifdef _WIN32
    const auto* statsFile = _wgetenv(L"OPENMW_OSG_STATS_FILE");
#else
    const auto* statsFile = std::getenv("OPENMW_OSG_STATS_FILE");
#endif

    std::filesystem::path path;
    if (statsFile != nullptr)
        path = statsFile;

    std::ofstream stats;
    if (!path.empty())
    {
        stats.open(path, std::ios_base::out);
        if (stats.is_open())
            Log(Debug::Info) << "OSG stats will be written to: " << path;
        else
            Log(Debug::Warning) << "Failed to open file to write OSG stats \"" << path
                                << "\": " << std::generic_category().message(errno);
    }

    // Setup profiler
    osg::ref_ptr<Resource::Profiler> statsHandler = new Resource::Profiler(stats.is_open(), *mVFS);

    initStatsHandler(*statsHandler);

    mViewer->addEventHandler(statsHandler);

    osg::ref_ptr<Resource::StatsHandler> resourcesHandler = new Resource::StatsHandler(stats.is_open(), *mVFS);
    mViewer->addEventHandler(resourcesHandler);

    if (stats.is_open())
        Resource::collectStatistics(*mViewer);

    // Start the game
    if (!mSaveGameFile.empty())
    {
        mStateManager->loadGame(mSaveGameFile);
    }
    else if (!mSkipMenu)
    {
        // start in main menu
        mWindowManager->pushGuiMode(MWGui::GM_MainMenu);

        if (mVFS->exists(MWSound::titleMusic))
            mSoundManager->streamMusic(MWSound::titleMusic, MWSound::MusicType::Normal);
        else
            Log(Debug::Warning) << "Title music not found";

        std::string_view logo = Fallback::Map::getString("Movies_Morrowind_Logo");
        if (!logo.empty())
            mWindowManager->playVideo(logo, /*allowSkipping*/ true, /*overrideSounds*/ false);
    }
    else
    {
        mStateManager->newGame(!mNewGame);
    }

    if (!mStartupScript.empty() && mStateManager->getState() == MWState::StateManager::State_Running)
    {
        mWindowManager->executeInConsole(mStartupScript);
    }

    std::unique_ptr<PerformanceLog> performanceLog;
    if (Settings::general().mPerformanceLog)
    {
        // name the script behind any single Lua call taking 30 ms or more
        LuaUtil::gSlowLuaCallLogMs = 30;
        performanceLog = std::make_unique<PerformanceLog>(
            mCfgMgr.getLogPath() / "performance-log.csv", *mViewer, *mResourceSystem->getImageManager());
        if (!performanceLog->isOpen())
            performanceLog.reset();
    }
    statsHandler->setAlwaysCollectEngineStats(performanceLog != nullptr);

    // Start the main rendering loop
    MWWorld::DateTimeManager& timeManager = *mWorld->getTimeManager();
    Misc::FrameRateLimiter frameRateLimiter = Misc::makeFrameRateLimiter(mEnvironment.getFrameRateLimit());
    const std::chrono::steady_clock::duration maxSimulationInterval(std::chrono::milliseconds(200));
    while (!mViewer->done() && !mStateManager->hasQuitRequest())
    {
        const double dt = std::chrono::duration_cast<std::chrono::duration<double>>(
                              std::min(frameRateLimiter.getLastFrameDuration(), maxSimulationInterval))
                              .count()
            * timeManager.getSimulationTimeScale();

        mViewer->advance(timeManager.getRenderingSimulationTime());

        const unsigned frameNumber = mViewer->getFrameStamp()->getFrameNumber();

        if (!frame(frameNumber, static_cast<float>(dt)))
        {
            std::this_thread::sleep_for(std::chrono::milliseconds(5));
            continue;
        }
        timeManager.updateIsPaused();
        if (!timeManager.isPaused())
        {
            timeManager.setSimulationTime(timeManager.getSimulationTime() + dt);
            timeManager.setRenderingSimulationTime(timeManager.getRenderingSimulationTime() + dt);
        }

        if (stats)
        {
            // The delay is required because rendering happens in parallel to the main thread and stats from there is
            // available with delay.
            constexpr unsigned statsReportDelay = 3;
            if (frameNumber >= statsReportDelay)
            {
                // Viewer frame number can be different from frameNumber because of loading screens which render new
                // frames inside a simulation frame.
                const unsigned currentFrameNumber = mViewer->getFrameStamp()->getFrameNumber();
                for (unsigned i = frameNumber; i <= currentFrameNumber; ++i)
                    reportStats(i - statsReportDelay, *mViewer, stats);
            }
        }

        if (performanceLog)
            performanceLog->update(mWindowManager->isGuiMode());

        frameRateLimiter.limit();
    }

    mLuaWorker->join();

    // Save user settings
    Settings::Manager::saveUser(mCfgMgr.getUserConfigPath() / "settings.cfg");
    Settings::ShaderManager::get().save();
    mLuaManager->savePermanentStorage(mCfgMgr.getUserConfigPath());
}

void OMW::Engine::setCompileAll(bool all)
{
    mCompileAll = all;
}

void OMW::Engine::setCompileAllDialogue(bool all)
{
    mCompileAllDialogue = all;
}

void OMW::Engine::setSoundUsage(bool soundUsage)
{
    mUseSound = soundUsage;
}

void OMW::Engine::setEncoding(const ToUTF8::FromType& encoding)
{
    mEncoding = encoding;
}

void OMW::Engine::setScriptConsoleMode(bool enabled)
{
    mScriptConsoleMode = enabled;
}

void OMW::Engine::setStartupScript(const std::filesystem::path& path)
{
    mStartupScript = path;
}

void OMW::Engine::setActivationDistanceOverride(int distance)
{
    mActivationDistanceOverride = distance;
}

void OMW::Engine::setWarningsMode(int mode)
{
    mWarningsMode = mode;
}

void OMW::Engine::enableFontExport(bool exportFonts)
{
    mExportFonts = exportFonts;
}

void OMW::Engine::setSaveGameFile(const std::filesystem::path& savegame)
{
    mSaveGameFile = savegame;
}

void OMW::Engine::setRandomSeed(unsigned int seed)
{
    mRandomSeed = seed;
}
