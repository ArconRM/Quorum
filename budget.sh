#!/usr/bin/env bash
set -e
docker compose -f docker-compose.yml -f docker-compose.gpu.yml run --rm --no-deps worker \
  python -m experiments.student --out runs/camera_v1 --seed "$1" --report "budget3_s$1" \
  --teachers mm-grounding-dino-large,llmdet-large,owlv2-large \
  --max-area mm-grounding-dino-large=0.03,llmdet-large=0.03,owlv2-large=0.03 \
  --cycle "2025-11-09,2025-11-15>2025-11-16" \
  --cycle "2025-11-09,2025-11-15,2025-11-16>2025-11-29,2025-11-30" \
  --cycle "2025-11-09,2025-11-15,2025-11-16,2025-11-29,2025-11-30>2025-12-06" \
  --cycle "2025-11-09,2025-11-15,2025-11-16,2025-11-29,2025-11-30,2025-12-06>2025-12-07" \
  --cycle "2025-11-09,2025-11-15,2025-11-16,2025-11-29,2025-11-30,2025-12-06,2025-12-07>2025-12-13" \
  --strategies "$2" 2>&1 | tee -a "runs/camera_v1/budget3_s$1.log"
