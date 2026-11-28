# Declarative NixOS module scaffold for MandalaOS `gate-hard` microVM hosts.
#
# Targets bare-metal / KVM hosts running `firecracker-snap-v1` (or Cloud Hypervisor
# via Astro's `microvm.nix`). Deliberately opt-in so the verified Gen2 `mandala-vm`
# profile in `flake.nix` remains unchanged until live KVM qualification completes.
{ config, lib, pkgs, ... }:

let
  cfg = config.services.mandalaGateHard;
in
{
  options.services.mandalaGateHard = {
    enable = lib.mkEnableOption "MandalaOS gate-hard KVM microVM host hardening";

    disableSmt = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Add `nosmt` kernel parameter on mutually distrustful multi-tenant hosts
        to mitigate cross-hyperthread L1/L2 cache-timing side channels.
      '';
    };

    dedicatedCpuset = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "2-7";
      description = ''
        Optional AllowedCPUs mask pinned onto `mandala-gate-hard.slice` for
        deterministic core isolation between microVM tenants and host daemons.
      '';
    };

    snapshotDir = lib.mkOption {
      type = lib.types.path;
      default = "/var/lib/mandala/fc-snapshots";
      description = ''
        Directory holding the 4 pinned Firecracker snapshot artifacts
        (`kernel.bin`, `rootfs.ext4`, `mem.snap`, `vmstate.snap`).
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    boot.kernelParams = lib.mkIf cfg.disableSmt [ "nosmt" ];

    # SideChannelLab sysctl baseline: block unprivileged perf counters & kernel pointers.
    boot.kernel.sysctl = {
      "kernel.perf_event_paranoid" = lib.mkDefault 3;
      "kernel.kptr_restrict" = lib.mkDefault 2;
      "kernel.dmesg_restrict" = lib.mkDefault 1;
      "kernel.unprivileged_bpf_disabled" = lib.mkDefault 2;
    };

    environment.systemPackages = with pkgs; [
      firecracker
      jq
      util-linux
    ];

    systemd.slices."mandala-gate-hard" = {
      description = "MandalaOS gate-hard isolated microVM slice";
      sliceConfig = {
        MemoryAccounting = true;
        CPUAccounting = true;
        IOAccounting = true;
      } // lib.optionalAttrs (cfg.dedicatedCpuset != null) {
        AllowedCPUs = cfg.dedicatedCpuset;
      };
    };

    systemd.tmpfiles.rules = [
      "d ${toString cfg.snapshotDir} 0750 root kvm -"
    ];
  };
}
