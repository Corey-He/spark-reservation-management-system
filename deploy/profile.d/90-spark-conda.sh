# Prevent pip --user fallback & ~/.local site-packages crosstalk between envs
export PYTHONNOUSERSITE=1
export PIP_USER=0
if [ -d /opt/conda ]; then
    export MAMBA_ROOT_PREFIX="/opt/conda"
fi

# System-wide read-only Conda + CUDA path & interactive personal default auto-activate
if [ -d /usr/local/cuda/bin ]; then
    case ":${PATH}:" in
        *":/usr/local/cuda/bin:"*) ;;
        *) export PATH="/usr/local/cuda/bin:${PATH}" ;;
    esac
fi

if [ -d /opt/conda/condabin ]; then
    case ":${PATH}:" in
        *":/opt/conda/condabin:"*) ;;
        *) export PATH="/opt/conda/condabin:${PATH}" ;;
    esac
fi

# Strictly guard conda shell hook & auto-activate to interactive shells only
# so scp / sftp / rsync / non-interactive SSH stay completely clean.
case "$-" in
    *i*)
        if [ -r /opt/conda/etc/profile.d/conda.sh ]; then
            . /opt/conda/etc/profile.d/conda.sh
        fi
        if [ -r /opt/conda/etc/profile.d/mamba.sh ]; then
            . /opt/conda/etc/profile.d/mamba.sh
        fi
        if [ -n "${HOME:-}" ] && [ -d "${HOME}/.conda/envs/default" ]; then
            export CONDA_ENVS_PATH="${HOME}/.conda/envs:/opt/conda/envs"
            export CONDA_PKGS_DIRS="${HOME}/.conda/pkgs,/opt/conda/pkgs"
            if [ "${CONDA_DEFAULT_ENV:-}" != "default" ] && [ "${CONDA_PREFIX:-}" != "${HOME}/.conda/envs/default" ]; then
                conda activate "${HOME}/.conda/envs/default" 2>/dev/null || true
            fi
        fi
        ;;
esac
