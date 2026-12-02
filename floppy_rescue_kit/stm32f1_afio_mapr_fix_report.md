# Greaseweazle F1 (`STM32F103`) 读盘 `0 flux` 故障排查与固件修复记录

## 1. 环境与故障现象

* **硬件平台**：Greaseweazle F1（STM32F103 Blue Pill 直连方案，72MHz，20kB SRAM，USB Full Speed）
* **主机与工具**：macOS（Apple Silicon `arm64`）、Greaseweazle Host Tools `gw 1.23`
* **原厂固件版本**：官方 `v1.6`（且经核查，上游 `keirf/greaseweazle-firmware` 最新 `master` 分支 `96cdb36` / `v1.8` 仍存在同一问题）
* **故障表现**：
  1. USB 枚举与通信完全正常（`gw info` 可正常识别型号与串口）。
  2. 软驱主轴控制、寻道（`seek`）以及索引脉冲测速（`gw rpm` 稳定测得约 `360.6 rpm`，走 `PB6` / `EXTI`）均完全正常。
  3. 执行 `gw read` 读取磁道时，始终报错 **`Raw Flux (0 flux in 0.00ms)`**；即便拔掉软驱排线、直接手动短接 `PB3`（`RDATA`）与 `GND` 制造电平跳变，DMA 捕获计数依然为 `0`。

---

## 2. 根因定位与原理解析

> [!IMPORTANT]
> 根据 STMicroelectronics **RM0008 参考手册**，`AFIO_MAPR` 寄存器中的 `SWJ_CFG[2:0]`（bits `26:24`，用于配置 JTAG/SWD 调试口开关）属于**只写位（Write-only）**，读取该字段时返回**未定义值（Undefined）**。

在 STM32F1 固件启动及软驱初始化流程中，存在如下前后覆盖关系：

1. **系统外设初始化阶段**（[stm32.c](file:///Users/fuchunming/11233/greaseweazle-firmware/src/mcu/stm32f1/stm32.c#L65-L69)）：
   `peripheral_init()` 正确执行了直接赋值 `afio->mapr = AFIO_MAPR_SWJ_CFG_DISABLED;`（写入 `4u << 24`），关闭了 JTAG-DP 与 SW-DP，将 `PB3`（默认复用为 `JTDO`）释放为普通 GPIO / 定时器重映射引脚。
2. **软驱通道初始化阶段**（[floppy.c](file:///Users/fuchunming/11233/greaseweazle-firmware/src/mcu/stm32f1/floppy.c#L86-L89)）：
   `floppy_mcu_init()` 在配置 `TIM2` 与 `TIM3` 部分重映射时，使用了**读-改-写（`|=`）**：
   ```c
   afio->mapr |= (AFIO_MAPR_TIM2_REMAP_PARTIAL_1
                  | AFIO_MAPR_TIM3_REMAP_PARTIAL);
   ```
   当 CPU 读取 `afio->mapr` 时，部分批次 STM32F103 或兼容芯片在 `SWJ_CFG[2:0]` 位返回 `0b000`（复位默认的 Full SWJ 状态）或其他脏值；随后 `|=` 将其原样写回 `AFIO_MAPR`，意外重新开启 JTAG，导致 **`PB3` 被硬件死锁回 `JTDO` 调试输出脚**，外部软驱 `RDATA` 脉冲无法送达 `TIM2_CH2`。

```mermaid
flowchart LR
    FDD["软驱 Pin 30 (RDATA)"] --> PB3["STM32 PB3 引脚"]
    MAPR["floppy.c: afio->mapr |= ... (读-改-写)"] -->|"SWJ_CFG 读出脏值写回"| JTAG["JTAG 重新激活 (PB3 锁死为 JTDO)"]
    JTAG -.->|"阻断输入捕获"| TIM2["TIM2_CH2 (Partial Remap 1)"]
    PB3 -->|"改为显式直接赋值后恢复导通"| TIM2
    TIM2 --> DMA["DMA1 Channel 7"]
    DMA --> USB["gw read 正常捕获磁通"]
```

> [!NOTE]
> 全仓检索 `afio->mapr` 可见，作者在 [at32f4/floppy.c](file:///Users/fuchunming/11233/greaseweazle-firmware/src/mcu/at32f4/floppy.c#L106-L107) 中已采用显式直接赋值 `afio->mapr = (...)`，在 [stm32f1/stm32.c](file:///Users/fuchunming/11233/greaseweazle-firmware/src/mcu/stm32f1/stm32.c#L69) 和 [fw_update.c](file:///Users/fuchunming/11233/greaseweazle-firmware/src/fw_update.c#L242) 中也都是直接赋值，唯独 `stm32f1/floppy.c` 遗留了 `|=`。整个 STM32F1 目标没有其他外设重映射位（`USART1` 使用默认 `PA9/PA10`），因此直接显式赋值不会丢失任何其他重映射配置。

---

## 3. 具体修改内容

基于上游提交 `96cdb365c7be6bfd2af16db5a99eefd858d9eaf9`（`v1.8`），共修改了 2 处：

### 3.1 固件核心修复：[floppy.c](file:///Users/fuchunming/11233/greaseweazle-firmware/src/mcu/stm32f1/floppy.c#L86-L89)

将 `afio->mapr |= ...` 改为包含 `AFIO_MAPR_SWJ_CFG_DISABLED` 的显式直接赋值 `=`：

```diff
diff --git a/src/mcu/stm32f1/floppy.c b/src/mcu/stm32f1/floppy.c
index 8013055..a638278 100644
--- a/src/mcu/stm32f1/floppy.c
+++ b/src/mcu/stm32f1/floppy.c
@@ -84,8 +84,9 @@ static void floppy_mcu_init(void)
            (GPI_bus == GPI_pull_up) ? "In" : "Ex");
 
     /* Remap timers to RDATA/WDATA pins. */
-    afio->mapr |= (AFIO_MAPR_TIM2_REMAP_PARTIAL_1
-                   | AFIO_MAPR_TIM3_REMAP_PARTIAL);
+    afio->mapr = (AFIO_MAPR_SWJ_CFG_DISABLED
+                  | AFIO_MAPR_TIM2_REMAP_PARTIAL_1
+                  | AFIO_MAPR_TIM3_REMAP_PARTIAL);
 
     configure_pin(rdata, GPI_bus);
```

**反汇编验证**（`out/stm32f1/prod/greaseweazle/target.elf` 中的 `floppy_init`）：
```armasm
80033cc: 4b57   ldr r3, [pc, #348]  @ 0x40010000 (AFIO_BASE)
80033ce: 4a58   ldr r2, [pc, #352]  @ 0x04000900 ((4u<<24) | (2u<<10) | (1u<<8))
80033d0: 2103   movs r1, #3
80033d2: 605a   str r2, [r3, #4]    @ 直接单次写入 afio->mapr，无前置 ldr 读取
```

### 3.2 macOS 交叉编译兼容修复：[Rules.mk](file:///Users/fuchunming/11233/greaseweazle-firmware/Rules.mk#L14)

固件本身使用 `-nostdlib` 且仅包含 `<stdint.h>`、`<stdarg.h>`、`<stddef.h>`、`<limits.h>` 四个独立环境（Freestanding）标准头（见 [decls.h](file:///Users/fuchunming/11233/greaseweazle-firmware/inc/decls.h#L13-L16)）。在 macOS Homebrew 等不附带 Newlib 宿主头的裸机 `arm-none-eabi-gcc`（如 GCC 16.2.0）下，未加 `-ffreestanding` 会导致 GCC 的 `stdint.h` 尝试 `#include_next <stdint.h>` 而报找不到头文件。补充 `-ffreestanding` 后即可在所有平台零警告通过 `-Wall -Werror`：

```diff
diff --git a/Rules.mk b/Rules.mk
index edf6221..1b02d6d 100644
--- a/Rules.mk
+++ b/Rules.mk
@@ -11,7 +11,7 @@ ifneq ($(VERBOSE),1)
 TOOL_PREFIX := @$(TOOL_PREFIX)
 endif
 
-FLAGS  = -g -Os -nostdlib -std=gnu99 -iquote $(ROOT)/inc
+FLAGS  = -g -Os -ffreestanding -nostdlib -std=gnu99 -iquote $(ROOT)/inc
 FLAGS += -Wall -Werror -Wno-format -Wdeclaration-after-statement
```

---

## 4. macOS 编译与刷写备忘

```bash
# 1. 安装交叉编译工具链、srec_cat 及 Python 依赖
brew install arm-none-eabi-gcc srecord
/usr/bin/python3 -m pip install --user crcmod intelhex

# 2. 编译完整发布包并校验 .upd
cd /Users/fuchunming/11233/greaseweazle-firmware
make clean && make -j4 dist PYTHON=/usr/bin/python3
/usr/bin/python3 scripts/mk_update.py verify out/greaseweazle-firmware-1.8/greaseweazle-firmware-1.8.upd

# 3. 短接 DCLK(PA14)-GND 上电进入 Bootloader 后刷入固件（gw 1.23 需带 --file）
gw update --file "/Users/fuchunming/11233/greaseweazle-firmware/out/greaseweazle-firmware-1.8/greaseweazle-firmware-1.8.upd"
```

---

## 5. 可直接发往上游 GitHub Issue 的英文回复模板

> [!TIP]
> 下面这段可以直接复制粘贴到 `keirf/greaseweazle` **Issue #657** 评论区，或在 `keirf/greaseweazle-firmware` 新建 Issue / PR 使用。

````markdown
Hi, confirming that I hit this exact issue on a Greaseweazle F1 (STM32F103 Blue Pill, 72MHz / 20kB SRAM) and that replacing the `afio->mapr |= ...` read-modify-write in `src/mcu/stm32f1/floppy.c` completely resolves it.

### Symptoms Before Fix
- Official firmware `v1.6` (and current `master` `96cdb36` / `v1.8` still has the same RMW)
- USB enumeration (`gw info`), head seek, and `gw rpm` (`~360.6 rpm` via `PB6` / `EXTI`) all worked normally.
- `gw read` always returned `Raw Flux (0 flux in 0.00ms)`, even when manually shorting `PB3` (`RDATA`) to `GND`.

### Root Cause Verification
Per ST RM0008, `SWJ_CFG[2:0]` (bits `26:24`) in `AFIO_MAPR` are **write-only** and return **undefined values** on read.
1. `peripheral_init()` in `src/mcu/stm32f1/stm32.c` writes `afio->mapr = AFIO_MAPR_SWJ_CFG_DISABLED;`.
2. Later, `floppy_mcu_init()` in `src/mcu/stm32f1/floppy.c` performs a read-modify-write:
   ```c
   afio->mapr |= (AFIO_MAPR_TIM2_REMAP_PARTIAL_1
                  | AFIO_MAPR_TIM3_REMAP_PARTIAL);
   ```
   Reading `afio->mapr` reads back undefined bits in `SWJ_CFG[2:0]` (e.g. `0b000` on affected STM32F103 batches/clones), re-enabling JTAG and locking `PB3` back onto `JTDO`, preventing `RDATA` transitions from reaching `TIM2_CH2` -> `DMA1_CH7`. (Notably, `src/mcu/at32f4/floppy.c` already uses an explicit `=` write for `afio->mapr`.)

### Patch Tested (`keirf/greaseweazle-firmware` @ `96cdb36`)
```diff
diff --git a/src/mcu/stm32f1/floppy.c b/src/mcu/stm32f1/floppy.c
index 8013055..a638278 100644
--- a/src/mcu/stm32f1/floppy.c
+++ b/src/mcu/stm32f1/floppy.c
@@ -84,8 +84,9 @@ static void floppy_mcu_init(void)
            (GPI_bus == GPI_pull_up) ? "In" : "Ex");
 
     /* Remap timers to RDATA/WDATA pins. */
-    afio->mapr |= (AFIO_MAPR_TIM2_REMAP_PARTIAL_1
-                   | AFIO_MAPR_TIM3_REMAP_PARTIAL);
+    afio->mapr = (AFIO_MAPR_SWJ_CFG_DISABLED
+                  | AFIO_MAPR_TIM2_REMAP_PARTIAL_1
+                  | AFIO_MAPR_TIM3_REMAP_PARTIAL);
 
     configure_pin(rdata, GPI_bus);
```

*(Side note for building on macOS with Homebrew's bare-metal `arm-none-eabi-gcc` 16.2 without newlib headers: adding `-ffreestanding` alongside `-nostdlib` in `Rules.mk` also allows `decls.h` to use GCC's freestanding `<stdint.h>` cleanly.)*

After building and flashing the patched `v1.8` `.upd` onto the F1 board, `PB3` / `TIM2_CH2` flux capture immediately started working across all cylinders:

```text
$ gw read 11.scp --drive=A
Reading c=0-81:h=0-1 revs=3
T0.0: Raw Flux (71166 flux in 493.92ms)
T0.1: Raw Flux (100086 flux in 640.68ms)
T1.0: Raw Flux (95134 flux in 608.20ms)
T1.1: Raw Flux (83271 flux in 634.46ms)
T2.0: Raw Flux (79305 flux in 612.20ms)
...
```
````
