// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include "KernariumRuntime.h"
#include "block/android_boot.hpp"

#include <cstddef>
#include <cstdint>

namespace kernarium::androidroot {

/* Which root provider an Android launch selects (runtime API 46; explicit
 * provider values in API 66): 0 boots the release's own ramdisk, 1 selects
 * Magisk (`root/init_boot-magisk.img`), and 2 selects KernelSU
 * (`ksu/init_boot-ksu.img`). Any other value is preserved so the caller can
 * reject it as an invalid argument. */

/* What a request states before the word was added to it. */
inline constexpr std::size_t bootSizeBeforeRoot =
    offsetof(kernarium_runtime_boot, android_root);

[[nodiscard]] inline uml::android::RootMode rootMode(
    const kernarium_runtime_boot& boot) noexcept
{
    if (boot.struct_size < bootSizeBeforeRoot + sizeof(boot.android_root))
        return uml::android::RootMode::off;
    using uml::android::RootMode;
    static_assert(static_cast<std::uint32_t>(RootMode::off) == KERNARIUM_RUNTIME_ANDROID_ROOT_OFF);
    static_assert(static_cast<std::uint32_t>(RootMode::magisk) == KERNARIUM_RUNTIME_ANDROID_ROOT_MAGISK);
    static_assert(static_cast<std::uint32_t>(RootMode::kernelsu) == KERNARIUM_RUNTIME_ANDROID_ROOT_KERNELSU);
    return static_cast<RootMode>(boot.android_root);
}

/* Whether an Android launch asks for the safe start (runtime API 47): the
 * run's first boot carries the one-shot argument that Android's safe mode and
 * Magisk's module switch follow (uml::android::safeModeArgument says which
 * boots carry it). A request carries one word for the whole run. */

/* What a request states before the word was added to it. */
inline constexpr std::size_t bootSizeBeforeSafeMode =
    offsetof(kernarium_runtime_boot, android_safe_mode);

/* Whether `boot` asks for the safe start: its struct_size covers the word and
 * the word is not zero. An older caller, whose request ends before the word,
 * and one that states zero ask for nothing. */
[[nodiscard]] inline bool safeMode(const kernarium_runtime_boot& boot) noexcept
{
    return boot.struct_size >=
               bootSizeBeforeSafeMode + sizeof(boot.android_safe_mode) &&
           boot.android_safe_mode != 0U;
}

} // namespace kernarium::androidroot
