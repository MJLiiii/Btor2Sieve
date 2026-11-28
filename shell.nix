# Development shell for NixOS.
#
# The pip wheels for z3-solver and cvc5 ship prebuilt shared libraries that
# link against libstdc++.so.6, which NixOS does not provide in a global
# library path. This shell supplies Python and exposes the C++ runtime so the
# project's .venv works unchanged.
#
# It also provides Pono (the downstream model checker used for cross-checking
# accepted constraints and measuring verification time) and a TeX Live with
# the packages Slides/ needs.
#
#   nix-shell                      # enter the shell
#   nix-shell --run 'python -m pytest -q'
{ pkgs ? import <nixpkgs> { } }:

let
  # Pono's official SV-COMP 2027 submission (tag svcomp27, commit 20b3aec0).
  # The archive contains a portfolio launcher and the standalone SMT engine.
  pono = pkgs.stdenvNoCC.mkDerivation {
    pname = "pono";
    version = "2.0.0-253-g20b3aec0";
    src = pkgs.fetchurl {
      url = "https://zenodo.org/records/24318466/files/pono-2.0.0-253-g20b3aec0.zip";
      hash = "sha256-g7G6qRULyJS54nieWFmly7YqBG/0hYahIlbzYs6RMSE=";
    };
    nativeBuildInputs = [ pkgs.unzip ];
    dontStrip = true;
    installPhase = ''
      install -Dm755 pono-bin "$out/bin/pono"
      mkdir -p "$out/share/licenses/pono"
      cp -r LICENSE LICENSES "$out/share/licenses/pono/"
    '';
    meta.platforms = [ "x86_64-linux" ];
  };

  # Slides/ uses beamer with the vendored SimplePlus theme, tikz, listings,
  # booktabs and the AMS packages.
  tex = pkgs.texliveSmall.withPackages (ps: with ps; [
    beamer
    pgf
    listings
    booktabs
    amsmath
    amsfonts
    latexmk
  ]);
in
pkgs.mkShell {
  packages = [ pkgs.python313 tex ]
    ++ pkgs.lib.optional (pkgs.stdenv.hostPlatform.system == "x86_64-linux") pono;

  LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath [
    pkgs.stdenv.cc.cc.lib  # libstdc++.so.6 for z3-solver / cvc5 wheels
    pkgs.zlib
  ];

  shellHook = ''
    if [ ! -d .venv ]; then
      echo "Creating .venv (run: pip install -e '.[dev,crosscheck]')"
      python -m venv .venv
    fi
    source .venv/bin/activate
  '';
}
