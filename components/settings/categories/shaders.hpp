#ifndef OPENMW_COMPONENTS_SETTINGS_CATEGORIES_SHADERS_H
#define OPENMW_COMPONENTS_SETTINGS_CATEGORIES_SHADERS_H

#include <components/settings/sanitizerimpl.hpp>
#include <components/settings/settingvalue.hpp>

#include <osg/Math>
#include <osg/Vec2f>
#include <osg/Vec3f>

#include <cstdint>
#include <string>
#include <string_view>

namespace Settings
{
    struct ShadersCategory : WithIndex
    {
        using WithIndex::WithIndex;

        SettingValue<bool> mForcePerPixelLighting{ mIndex, "Shaders", "force per pixel lighting" };
        SettingValue<bool> mClampLighting{ mIndex, "Shaders", "clamp lighting" };
        SettingValue<bool> mParticlePointLighting{ mIndex, "Shaders", "particle point lighting" };
        SettingValue<bool> mAutoUseObjectNormalMaps{ mIndex, "Shaders", "auto use object normal maps" };
        SettingValue<bool> mAutoUseObjectSpecularMaps{ mIndex, "Shaders", "auto use object specular maps" };
        SettingValue<bool> mAutoUseTerrainNormalMaps{ mIndex, "Shaders", "auto use terrain normal maps" };
        SettingValue<bool> mAutoUseTerrainSpecularMaps{ mIndex, "Shaders", "auto use terrain specular maps" };
        SettingValue<std::string> mNormalMapPattern{ mIndex, "Shaders", "normal map pattern" };
        SettingValue<std::string> mNormalHeightMapPattern{ mIndex, "Shaders", "normal height map pattern" };
        SettingValue<std::string> mSpecularMapPattern{ mIndex, "Shaders", "specular map pattern" };
        SettingValue<std::string> mTerrainSpecularMapPattern{ mIndex, "Shaders", "terrain specular map pattern" };
        SettingValue<bool> mApplyLightingToEnvironmentMaps{ mIndex, "Shaders", "apply lighting to environment maps" };
        SettingValue<bool> mClusteredLighting{ mIndex, "Shaders", "clustered lighting" };
        SettingValue<bool> mClassicFalloff{ mIndex, "Shaders", "classic falloff" };
        SettingValue<bool> mMatchSunlightToSun{ mIndex, "Shaders", "match sunlight to sun" };
        SettingValue<float> mLightRadiusMultiplier{ mIndex, "Shaders", "light radius multiplier",
            makeClampSanitizerFloat(1, 100) };
        SettingValue<float> mMaximumLightDistance{ mIndex, "Shaders", "maximum light distance",
            makeMaxSanitizerFloat(0) };
        SettingValue<float> mLightFadeStart{ mIndex, "Shaders", "light fade start", makeClampSanitizerFloat(0, 1) };
        SettingValue<int> mMaxLights{ mIndex, "Shaders", "max lights", makeClampSanitizerInt(2, 64) };
        SettingValue<float> mMinimumInteriorBrightness{ mIndex, "Shaders", "minimum interior brightness",
            makeClampSanitizerFloat(0, 1) };
        SettingValue<bool> mHeldLightShadows{ mIndex, "Shaders", "held light shadows" };
        SettingValue<int> mHeldLightShadowResolution{ mIndex, "Shaders", "held light shadow resolution",
            makeClampSanitizerInt(128, 2048) };
        SettingValue<float> mHeldLightShadowMinCasterSize{ mIndex, "Shaders", "held light shadow min caster size",
            makeClampSanitizerFloat(0, 64) };
        SettingValue<float> mHeldLightShadowCacheDistance{ mIndex, "Shaders", "held light shadow cache distance",
            makeClampSanitizerFloat(0, 32) };
        SettingValue<float> mHeldLightShadowDistance{ mIndex, "Shaders", "held light shadow distance",
            makeClampSanitizerFloat(0, 16384) };
        SettingValue<bool> mLampShadows{ mIndex, "Shaders", "lamp shadows" };
        SettingValue<int> mLampShadowResolution{ mIndex, "Shaders", "lamp shadow resolution",
            makeClampSanitizerInt(128, 1024) };
        SettingValue<bool> mLampShadowClutter{ mIndex, "Shaders", "lamp shadow clutter" };
        SettingValue<int> mLampShadowLiveLamps{ mIndex, "Shaders", "lamp shadow live lamps",
            makeClampSanitizerInt(1, 8) };
        SettingValue<int> mLampShadowMaxLamps{ mIndex, "Shaders", "lamp shadow max lamps",
            makeClampSanitizerInt(1, 128) };
        SettingValue<int> mLampShadowFacesPerFrame{ mIndex, "Shaders", "lamp shadow faces per frame",
            makeClampSanitizerInt(1, 48) };
        SettingValue<bool> mAntialiasAlphaTest{ mIndex, "Shaders", "antialias alpha test" };
        SettingValue<bool> mAdjustCoverageForAlphaTest{ mIndex, "Shaders", "adjust coverage for alpha test" };
        SettingValue<bool> mSoftParticles{ mIndex, "Shaders", "soft particles" };
        SettingValue<bool> mWeatherParticleOcclusion{ mIndex, "Shaders", "weather particle occlusion" };
        SettingValue<float> mWeatherParticleOcclusionSmallFeatureCullingPixelSize{ mIndex, "Shaders",
            "weather particle occlusion small feature culling pixel size" };
    };
}

#endif
