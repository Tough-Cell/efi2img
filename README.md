# efi2img

把一个 `.efi` 文件打包成 **Ventoy 可直接启动的 `esp.img`**。

```text
efi2img xxx.efi             ->  xxx.img
efi2img xxx.efi -o yyy.img  ->  yyy.img
```

纯 Python 3.6+，零第三方依赖，不需要 root、不需要 `dd` / `mkfs.vfat` / `mtools`，Windows、Linux、macOS 都能跑。

---

## 什么时候用它

Ventoy 本身就支持直接启动单个 `.efi` 文件，拖进 U 盘就能在菜单里选。这个工具是为需要 **img 形态** 的场景准备的：脚本化批量生成、统一按镜像管理、或者某些流程只接受 `.img`。产出的镜像与 Ventoy 官方 `espack` 工具生成的 `esp.img` 结构等价，可以直接放进 Ventoy U 盘启动。

只有一个 EFI 文件要打包时用它最省事；如果你要塞一整个 `EFI/` 目录（多个文件、多层结构），请改用官方 `espack`。

## 安装

目录里一共四个文件：

| 文件 | 作用 |
| --- | --- |
| `efi2img.py` | 主程序，可直接 `python3 efi2img.py xxx.efi` |
| `efi2img` | Linux/macOS 启动入口 |
| `efi2img.bat` | Windows 启动入口 |
| `README.md` | 本说明 |

**Linux / macOS**

```bash
chmod +x efi2img efi2img.py
sudo ln -s "$(pwd)/efi2img" /usr/local/bin/efi2img   # 或者把本目录加入 PATH
efi2img --selftest                                    # 验证安装
```

**Windows**

把本目录加入 `PATH`（或直接在目录里开命令行），需要 Python 3.6+：

```bat
efi2img xxx.efi
```

也可以用 `py efi2img.py xxx.efi` 直接调用主程序。

---

## 用法

```text
efi2img [选项] <输入.efi>

  -o, --output FILE    输出文件，默认是「输入文件名去掉扩展名 + .img」
  -a, --arch ARCH      目标架构：x64 / ia32 / aa64 / arm，默认从文件名推断
  -n, --name NAME      自定义 8.3 文件名，例如 MEMTEST.EFI
  -m, --mbr            用 MBR 分区表（0xEF）代替默认的 GPT
  -e, --extra MB       ESP 内额外空闲空间，单位 MiB，默认 2
  -l, --label LABEL    FAT 卷标 / GPT 分区名，默认 ESP
  -q, --quiet          不打印摘要
      --info FILE      检查一个已有镜像的结构并校验 CRC / FAT 链
      --selftest       内置往返自检，不需要任何输入文件
      --version        显示版本
```

常用例子：

```bash
efi2img shell.efi                       # -> shell.img，\EFI\BOOT\BOOTX64.EFI
efi2img memtest.efi -o tools.img        # -> tools.img
efi2img BOOTAA64.EFI                    # 自动识别为 aa64
efi2img app.efi -a ia32                 # 强制生成 \EFI\BOOT\BOOTIA32.EFI
efi2img app.efi -n SHELL.EFI            # 自定义短名
efi2img app.efi -m -l MYESP -e 16       # MBR 分区表 + 16 MiB 空闲
efi2img --info tools.img                # 回读校验
```

**同名输出默认直接覆盖**，不会询问；`-o` 指向的目录必须已存在。

## 生成的镜像长什么样

默认输出与 `espack` 默认参数一致（GPT 全盘镜像）：

| LBA | 内容 |
| --- | --- |
| 0 | 保护 MBR（0xEE） |
| 1 | 主 GPT 头（含 CRC） |
| 2–33 | 主 GPT 分区表，128 项，ESP 类型 GUID |
| 34–63 | 零填充，分区对齐到 64 扇区 / 32 KiB |
| 64 … | **FAT16 ESP 分区**，内含 `\EFI\BOOT\BOOTX64.EFI` |
| 末尾 40 扇区 | 备份 GPT（7 零 + 32 分区表 + 1 头） |

加 `-m` 时改为 MBR 分区表：0 号分区 `Active=0x80 / Type=0xEF / StartLBA=64`，末尾追加 8 个零扇区。

分区大小按 64 KiB 粒度计算：文件内容 + 两个目录 + 最小 5 MiB + 1 MiB 余量 + `-e` 指定的额外空间。单个小 EFI 通常得到 **8 MiB 分区 / 约 8.05 MiB 镜像**；文件变大时自动扩容，并自动调整每簇扇区数，保证始终是合法的 FAT16。

## 架构与文件名

| 参数 | 镜像内路径 | FAT 8.3 短名 | 典型机器 |
| --- | --- | --- | --- |
| `x64`（默认） | `\EFI\BOOT\BOOTX64.EFI` | `BOOTX64 EFI` | 普通 64 位 PC |
| `ia32` | `\EFI\BOOT\BOOTIA32.EFI` | `BOOTIA32EFI` | 32 位 UEFI 平板/老设备 |
| `aa64` | `\EFI\BOOT\BOOTAA64.EFI` | `BOOTAA64EFI` | ARM64 |
| `arm` | `\EFI\BOOT\BOOTARM.EFI` | `BOOTARM EFI` | ARM32 |

不带 `-a` 时按输入文件名猜：含 `aa64/aarch64/arm64` → aa64，含 `ia32/i386/x86_32` → ia32，含 `arm` → arm，其余 → x64。`-n` 必须能放进 FAT 8.3（主名 ≤ 8 字符、扩展名 ≤ 3 字符），否则直接报错，避免生成一个固件找不到的文件。

## 验证镜像

```bash
efi2img --info xxx.img          # 校验 GPT CRC、FAT 链、回读文件长度
efi2img --selftest              # 纯 Python 往返自检（GPT + MBR 两种布局）
fdisk -l xxx.img                # 应看到 8 MiB 的 "EFI System" 分区，起始 LBA 64
```

Linux 上想用独立工具再验一遍 FAT，可以把 ESP 分区抽出来交给 `fsck.fat`：

```bash
python3 - <<'PY'
import efi2img
b = open('xxx.img','rb').read()
i = efi2img.inspect_image('xxx.img')
open('part.img','wb').write(b[64*512:(64+i['part_sectors'])*512])
PY
fsck.fat -n part.img            # 应无报错，形如 "4 files, 270/16223 clusters"
```

本工具交付前已用 `fsck.fat 4.2`、`fdisk`、`file` 以及 SHA-256 字节回读验证过：GPT/MBR 两种布局、20 MiB 大文件、四种架构命名均通过。

## 放进 Ventoy 用

把生成的 `.img` 复制到 Ventoy U 盘第一个分区（数据分区）任意目录，重启从 U 盘启动，在 Ventoy 菜单里选中该 `.img` 回车即可。

几点提醒：

- **架构要对上**：64 位 PC 用 `BOOTX64.EFI`，ARM64 机器要 `-a aa64`。
- **Secure Boot**：Ventoy 默认会绕过校验；若机器开了严格安全启动，首次启动按提示在 MokManager 里注册 Ventoy 密钥。
- 生成的 EFI 文件本身没被签名或修改，字节内容与输入完全一致。

## 限制

- 只放**一个** EFI 文件，目录结构固定为 `\EFI\BOOT\`。
- FAT16 卷，单文件实际上限约 2 GiB（远超任何真实 UEFI 应用）；超过会明确报错而不是生成坏镜像。
- 文件名必须是 8.3 短名，`BOOTRISCV64.EFI` 这类超长主名需要长文件名支持，本工具不支持，请用 `-n` 指定短名或改用 `espack`。
- 不会修改输入文件，也不做 PE/EFI 格式校验——传进来的字节原样写进去。

## 与 espack 对比

| | efi2img | espack |
| --- | --- | --- |
| 输入 | 单个 `.efi` | 整个 `ESP/` 目录 |
| 默认分区表 | GPT（`-m` 切 MBR） | GPT（`-m` 切 MBR） |
| 文件系统 | FAT16 | FAT16 |
| 分区起点 | LBA 64 | LBA 64 |
| 依赖 | 仅 Python 3.6+ | 官方预编译二进制 |
| 适合 | 命令行 / 批量 / 自动化 | 手工打包复杂目录 |

可自由使用和修改。
