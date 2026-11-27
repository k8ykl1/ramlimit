{
  description = "ramlimit - cap an app's RAM with cgroup v2, with a BUI GUI";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };

      # BUI is not in nixpkgs (checked against nixos-unstable), so package
      # the upstream CPython 3.14 wheel ourselves.
      blenderui = pkgs.python314Packages.buildPythonPackage {
        pname = "blenderui";
        version = "0.6.0";
        format = "wheel";
        src = pkgs.fetchurl {
          url = "https://files.pythonhosted.org/packages/18/88/3932906f7cce782885ffc0eeae450cbeaf595c70e56b3e78aea7a5d58bc7/blenderui-0.6.0-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl";
          hash = "sha256-+4waYNQJE+Tuh1UJBJ62IsHdDFdSW68IguHeT7Oziy4=";
        };
        doCheck = false;
      };

      python = pkgs.python314.withPackages (ps: [ blenderui ]);

      source = builtins.path {
        path = ./.;
        name = "ramlimit";
        filter = path: _type:
          let base = builtins.baseNameOf path; in
          base != ".venv" && base != "__pycache__" && base != ".git";
      };
    in {
      packages.${system} = {
        default = blenderui;
        blenderui = blenderui;
      };

      devShells.${system}.default = pkgs.mkShellNoCC {
        packages = [
          python
          pkgs.libX11
          pkgs.libxext
          pkgs.libGL
          pkgs.xhost
        ];
        shellHook = ''
          export BUI_HOST=native
          export LD_LIBRARY_PATH="${pkgs.stdenv.cc.cc.lib}/lib:${pkgs.libGL}/lib:${pkgs.libX11}/lib:${pkgs.libxext}/lib:$LD_LIBRARY_PATH"
          echo "ramlimit: BUI $(python -c 'import blenderui; print(blenderui.__version__)') ready."
          echo "ramlimit: run ./run_gui.sh"
        '';
      };

      apps.${system}.gui = {
        type = "app";
        program = toString (pkgs.writeShellScript "ramlimit-gui" ''
          export PATH="${python}/bin:${pkgs.xhost}/bin:$PATH"
          export RAMLIMIT_PYTHON="${python}/bin/python3"
          export LD_LIBRARY_PATH="${pkgs.stdenv.cc.cc.lib}/lib:${pkgs.libGL}/lib:${pkgs.libX11}/lib:${pkgs.libxext}/lib:$LD_LIBRARY_PATH"
          unset PYTHONHOME PYTHONPATH
          exec ${source}/run_gui.sh "$@"
        '');
      };
    };
}
