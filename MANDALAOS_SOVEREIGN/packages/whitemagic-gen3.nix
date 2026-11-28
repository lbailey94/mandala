# WhiteMagic Gen3 (`wm3` + `wm-sandbox`) Nix package scaffold.
#
# Opt-in companion to `packages/whitemagic.nix` (which keeps the verified Gen2
# v9.2.9 VM pin stable). Override locally against a Gen3 checkout via:
#   nix build --impure --expr 'let p = import <nixpkgs> {}; in p.callPackage ./packages/whitemagic-gen3.nix { src = /path/to/WMgen3; }'
{
  lib,
  rustPlatform,
  src,
  version ? "11.3.0-gen3",
}:

rustPlatform.buildRustPackage {
  pname = "whitemagic-gen3";
  inherit version src;

  cargoLock.lockFile = src + "/Cargo.lock";

  cargoBuildFlags = [
    "--bin"
    "wm3"
    "--bin"
    "wm-sandbox"
  ];

  doCheck = false;

  meta = {
    description = "WhiteMagic Gen3 substrate CLI (`wm3`) and Landlock ABI 8 runner (`wm-sandbox`)";
    homepage = "https://github.com/lbailey94/whitemagic";
    license = lib.licenses.mit;
    mainProgram = "wm3";
    platforms = lib.platforms.linux;
  };
}
