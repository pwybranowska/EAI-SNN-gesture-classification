# Gesture recognition with Spiking Neural Network on FPGA

#### Authors
- Maria Krzyżowska
- Julia Wiktorowicz
- Patrycja Wybranowska

#### Report available [here](https://www.overleaf.com/project/6b0621637009dba94ff8e62e/share#a9d281f9dfeb109ac40b0b2dfd3a57b1b68f9d4596c642e5)

Hardware we're planning to use:
- For integration with sensor: Enclustra Mercury XU9
- For testing: Enclustra Mercury XU5
- Event camera (not specified yet)

Dataset:
https://tonic.readthedocs.io/en/main/autoapi/tonic/datasets/dvsgesture/index.html

## 8.12.2026r.
- Datasets overview
- Chosen dataset: [DVS Gesture](https://www.kaggle.com/datasets/xingfenyizhen/dvsgesture128) (128x128, 11 gesture categories, 3 different lighting conditions)
- Plan for the next milestone:
  - SNN implementation and training
  - Hyperparameter optimization with Optuna
 
 ## 15.12.2026r.
 - SNN implementation
 - Hyperparameters optimized with Optuna based on FPGA validation accuracy
 - Plan for the next milestone:
   - Test how accuracy changes for different number and sizes of hidden layers

<img src="https://media1.tenor.com/m/y4dpQ11IugUAAAAC/pikachu-chair.gif" alt="czikap" width="200">
