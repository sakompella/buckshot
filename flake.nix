{
  description = "Buckshot Roulette research: simulators and tooling";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    rust-overlay = {
      url = "github:oxalica/rust-overlay";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.uv2nix.follows = "uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    git-hooks = {
      url = "github:cachix/git-hooks.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = { self, nixpkgs, rust-overlay, pyproject-nix, uv2nix, pyproject-build-systems, git-hooks, ... }:
    let
      inherit (nixpkgs) lib;
      # x86_64-darwin is gone: nixpkgs 26.11 dropped it.
      systems = [ "aarch64-darwin" "aarch64-linux" "x86_64-linux" ];
      pkgsFor = lib.genAttrs systems (system: import nixpkgs {
        inherit system;
        overlays = [ rust-overlay.overlays.default ];
      });
      forEachSystem = f: lib.genAttrs systems (system: f pkgsFor.${system});

      # The single Rust pin: rustup reads rust-toolchain.toml outside Nix, and the
      # flake builds the exact same toolchain from the same file.
      toolchainFor = pkgs: pkgs.rust-bin.fromRustupToolchainFile ./rust-toolchain.toml;
      # The crates of the one Cargo workspace (Cargo.toml at the root), vendored from its Cargo.lock.
      cargoDepsFor = pkgs: pkgs.rustPlatform.importCargoLock { lockFile = ./Cargo.lock; };

      # The pre-commit hooks are plain commands in sim/rust/pre-commit-config.json,
      # which `bash sim/rust/install-hooks.sh` installs for plain pre-commit or prek.
      # The dev shell installs nothing and changes no git config. `nix flake check`
      # runs the hooks on the whole tree, with the crates vendored.
      hookConfig = (builtins.head (lib.importJSON ./sim/rust/pre-commit-config.json).repos).hooks;
      hooks = lib.genAttrs (builtins.filter (system: git-hooks.lib ? ${system}) systems) (system:
        let pkgs = pkgsFor.${system}; in
        git-hooks.lib.${system}.run {
          src = ./.;
          settings.rust.check.cargoDeps = cargoDepsFor pkgs;
          hooks = lib.listToAttrs (map (hook: lib.nameValuePair hook.id (removeAttrs hook [ "id" ] // {
            enable = true;
            # Clippy and rustfmt come from the same toolchain file.
            extraPackages = [ (toolchainFor pkgs) ];
          })) hookConfig);
        });

      # Python: the uv workspace (pyproject.toml + uv.lock at the root) as a uv2nix virtualenv of
      # tools/ alone, providing the `dev` command and everything the tools/ scripts and tests need,
      # and NumPy for the ml/ tests that run without PyTorch. ml/ is a member, so its pyproject.toml
      # is in the source, but its maturin package is not selected and never built. The source is
      # only what the package build reads, so an analysis edit does not rebuild the env.
      toolsEnv = pkgs:
        let
          workspace = uv2nix.lib.workspace.loadWorkspace {
            workspaceRoot = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.unions [ ./pyproject.toml ./uv.lock ./tools/pyproject.toml ./tools/dev/src ./ml/pyproject.toml ];
            };
          };
          pythonSet = (pkgs.callPackage pyproject-nix.build.packages { python = pkgs.python3; }).overrideScope
            (lib.composeManyExtensions [
              pyproject-build-systems.overlays.wheel
              (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
            ]);
        in pythonSet.mkVirtualEnv "buckshot-tools-env" { buckshot-tools = [ ]; };

    in {
      packages = forEachSystem (pkgs: rec {
        bend = pkgs.callPackage ./nix/bend.nix { };
        bendtt = pkgs.callPackage ./nix/bendtt.nix { inherit bend; };
      });

      # arena-python: ruff, ruff format and ty over tools/, then the tools/arena, tools/arena/analysis and tools/dev
      # unit tests, in the tools/ env (some call Bend and node). Its source is only what those read, so a docs change does not rerun it.
      checks = forEachSystem (pkgs:
        let system = pkgs.stdenv.hostPlatform.system; in
        lib.optionalAttrs (hooks ? ${system}) { pre-commit-check = hooks.${system}; }
        // {
          arena-python = pkgs.runCommand "arena-python-tests" {
            nativeBuildInputs = [ (toolsEnv pkgs) self.packages.${system}.bend pkgs.nodejs_22 pkgs.ruff pkgs.ty ];
            src = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.unions [ ./pyproject.toml ./tools ./web ./sim ];
            };
          } ''
            cp -r $src src && chmod -R u+w src && cd src
            export HOME=$TMPDIR
            ruff check tools
            ruff format --check tools
            ty check --project . --python ${toolsEnv pkgs} tools
            (cd tools/arena && python -m unittest discover -s . -p 'test_*.py')
            (cd tools/arena/analysis && python -m unittest discover -s .)
            (cd tools/dev && BUCKSHOT_HEAVY_MEM_BUDGET=8G python -m unittest discover -s tests -t .)
            touch $out
          '';

          # ml: rustfmt, clippy and the buckshot-env tests over the ml/ crates of the Cargo workspace, then
          # ruff, ruff format and the buckshot_ml and buckshot_mimic unit tests against the built extension,
          # in the tools env. That env has no PyTorch, so the torch tests skip.
          ml = pkgs.stdenv.mkDerivation {
            name = "ml-checks";
            src = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.unions [ ./Cargo.toml ./Cargo.lock ./clippy.toml ./rustfmt.toml ./pyproject.toml ./ml ./sim/rust ];
            };
            cargoDeps = cargoDepsFor pkgs;
            nativeBuildInputs = [ pkgs.rustPlatform.cargoSetupHook (toolchainFor pkgs) (toolsEnv pkgs) pkgs.ruff ];
            PYO3_PYTHON = "${toolsEnv pkgs}/bin/python";
            buildPhase = ''
              crates="-p buckshot-env -p buckshot-env-py -p buckshot-mimic-extract"
              cargo fmt --check $crates
              cargo clippy --offline $crates --all-targets -- -D warnings
              cargo test --offline -p buckshot-env --release
              cargo build --offline -p buckshot-env-py --release
              cp target/release/libbuckshot_env.so ml/buckshot_ml/_native.so
              cd ml
              ruff check
              ruff format --check
              PYTHONPATH=. python -m unittest discover -s buckshot_ml -t .
              PYTHONPATH=.:mimic python -m unittest discover -s mimic/buckshot_mimic -t mimic
            '';
            installPhase = "touch $out";
          };
        });

      apps = forEachSystem (pkgs: {
        # `nix run .#dev -- ...`: the `dev` command of tools/ in the uv2nix virtualenv.
        dev = { type = "app"; program = "${toolsEnv pkgs}/bin/dev"; };
      });

      devShells = forEachSystem (pkgs:
        let
          inherit (self.packages.${pkgs.stdenv.hostPlatform.system}) bend bendtt;
          toolchain = toolchainFor pkgs;
        in {
          default = pkgs.mkShell ({
            packages = [ bend pkgs.bun pkgs.nodejs_22 (toolsEnv pkgs) pkgs.uv
              toolchain pkgs.rust-analyzer pkgs.cargo-mutants pkgs.pre-commit pkgs.resvg ];
            BEND = "${bend}/bin/bend";
            BENDTT = "${bendtt}/bin/bendtt";
            # The tools env already has the tools/ packages of uv.lock.
            UV_NO_SYNC = "1";
            UV_PYTHON_DOWNLOADS = "never";
          } // lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
            LD_LIBRARY_PATH = lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib ];
          });
        });
    };
}
