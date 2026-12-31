import os
import subprocess
import sys

# python dvs_gesture_spiker_hlt.py --hidden 64,64
# python optuna_search_hlt.py --hidden 64,64 --n-trials 40
# python dvs_gesture_spiker_hlt.py --params best_params_64x64.json --vhdl

# ew można trochę odciążyć kompa i dać mniej workerów, ale jak Marysi działało tamto to można zostawić ig

# run("dvs_gesture_spiker_hlt.py", "--hidden", hidden, "--num-workers", "4")
# run("optuna_search.py", "--hidden", hidden, "--n-trials", str(N_TRIALS), "--num-workers", "4")
# run("dvs_gesture_spiker_hlt.py", "--params", best, "--vhdl", "--num-workers", "4")


# później wygenerujemy vhdle
# python dvs_gesture_spiker_hlt.py --params best_params_128.json --checkpoint Trained/dvs_gesture_128_optimized.pt --vhdl


# ARCHS = ["128", "64,64", "32,32,32,32"]
ARCHS = ["120,120", "149,149", "152,111"]
N_TRIALS = 40
PY = sys.executable

def run(*cmd):
    print("\n>>>", " ".join(cmd), flush=True)
    subprocess.run([PY, *cmd], check=True)


for hidden in ARCHS:
    tag = hidden.replace(",", "x")
    best = f"best_params_{tag}.json"

    if not os.path.isfile(f"Trained/dvs_gesture_{tag}.pt"):
        run("dvs_gesture_spiker_hlt.py", "--hidden", hidden)

    if not os.path.isfile(best):
        run("optuna_search_hlt.py", "--hidden", hidden, "--n-trials", str(N_TRIALS))

    # run("dvs_gesture_spiker_hlt.py", "--params", best, "--vhdl")
