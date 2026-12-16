// Generated shared API response fixtures; no live endpoints.

import type { components } from './judgment-schema';

export const captureResponseFixture = {
  "revision_id": "rev-example-1",
  "revision_no": 1,
  "draft_version": 1,
  "save_state": "saved",
  "processing": {
    "run_id": "run-example-1",
    "revision_id": "rev-example-1",
    "recipe_version": "decompose/1",
    "input_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "state": "queued",
    "error": null
  }
} satisfies components['schemas']['CaptureResponse'];

export const insightsResponseFixture = {
  "revision_id": "rev-example-1",
  "source_version": 1,
  "processing": {
    "run_id": "run-example-1",
    "revision_id": "rev-example-1",
    "recipe_version": "decompose/1",
    "input_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "state": "preview_ready",
    "error": null
  },
  "summary": "记录了改方案与散步之间的一次选择。",
  "events": [],
  "case_refs": [
    {
      "case_id": "case-example-1",
      "case_version": 1
    }
  ],
  "question": null,
  "question_case": null,
  "unknowns": [
    "目标未知"
  ]
} satisfies components['schemas']['InsightsResponse'];

export const casePreviewResponseFixture = {
  "case": {
    "schema_version": "pensieve-judgment/1",
    "case_id": "case-example-1",
    "case_version": 1,
    "owner_id": "fixture-owner",
    "episode_id": "episode-example-1",
    "lineage_group_id": "group-example-1",
    "recorded_at": "2026-09-28T21:00:00+08:00",
    "occurred_at": null,
    "information_cutoff": null,
    "time_precision": "unknown",
    "context": {
      "time_of_day": "晚上",
      "available_minutes": 30,
      "energy": "很低",
      "goal": null,
      "constraints": []
    },
    "options": [
      {
        "option_id": "revise",
        "text": "改方案",
        "duration_minutes": null,
        "origin": "source",
        "confirmed": true
      },
      {
        "option_id": "walk",
        "text": "散步",
        "duration_minutes": null,
        "origin": "source",
        "confirmed": true
      }
    ],
    "question": {
      "question_id": "endorsed",
      "question_version": 1,
      "options_version": 1,
      "type": "choice",
      "task": "predict_endorsed_action",
      "prompt": "如果只按当时知道的信息，你希望选择哪项？"
    },
    "observed_option_id": "walk",
    "outcome": "回来轻松了一点",
    "label": {
      "label_version": 1,
      "answer_id": "answer-example-1",
      "question_id": "endorsed",
      "question_version": 1,
      "options_version": 1,
      "option_id": "revise",
      "source": "user",
      "label_mode": "retrospective_endorsement",
      "label_observed_at": "2026-09-28T21:05:00+08:00"
    },
    "field_evidence": {
      "context.time_of_day": [
        {
          "revision_id": "rev-example-1",
          "segment_id": "seg-example-1",
          "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
          "start": 0,
          "end": 2,
          "quote": "今晚",
          "origin": "user"
        }
      ],
      "context.available_minutes": [
        {
          "revision_id": "rev-example-1",
          "segment_id": "seg-example-1",
          "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
          "start": 2,
          "end": 8,
          "quote": "只剩30分钟",
          "origin": "user"
        }
      ],
      "context.energy": [
        {
          "revision_id": "rev-example-1",
          "segment_id": "seg-example-1",
          "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
          "start": 9,
          "end": 13,
          "quote": "精力很低",
          "origin": "user"
        }
      ],
      "options.revise": [
        {
          "revision_id": "rev-example-1",
          "segment_id": "seg-example-1",
          "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
          "start": 14,
          "end": 17,
          "quote": "改方案",
          "origin": "user"
        }
      ],
      "options.walk": [
        {
          "revision_id": "rev-example-1",
          "segment_id": "seg-example-1",
          "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
          "start": 18,
          "end": 20,
          "quote": "散步",
          "origin": "user"
        }
      ],
      "observed_option_id": [
        {
          "revision_id": "rev-example-1",
          "segment_id": "seg-example-1",
          "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
          "start": 23,
          "end": 28,
          "quote": "我选了散步",
          "origin": "user"
        }
      ],
      "outcome": [
        {
          "revision_id": "rev-example-1",
          "segment_id": "seg-example-1",
          "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
          "start": 29,
          "end": 36,
          "quote": "回来轻松了一点",
          "origin": "user"
        }
      ]
    },
    "status": "approved",
    "usage": {
      "assistance": true,
      "training": true
    },
    "blocking_reasons": [],
    "memory_context": "none"
  },
  "target_format": "agentjev",
  "model_input": null,
  "blocking_reasons": [
    "upstream_contract_unverified"
  ]
} satisfies components['schemas']['CasePreviewResponse'];

export const exportPreviewResponseFixture = {
  "membership_hash": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "eligibility_version": 1,
  "partition_protocol": "source-group/1",
  "counts": {
    "train": {
      "cases": 0,
      "questions": 0,
      "lineage_groups": 0
    },
    "dev": {
      "cases": 0,
      "questions": 0,
      "lineage_groups": 0
    },
    "calibration": {
      "cases": 0,
      "questions": 0,
      "lineage_groups": 0
    },
    "test": {
      "cases": 0,
      "questions": 0,
      "lineage_groups": 0
    }
  },
  "exclusions": [
    {
      "case": {
        "case_id": "case-example-1",
        "case_version": 1
      },
      "reasons": [
        "upstream_contract_unverified"
      ]
    }
  ],
  "preview_samples": [
    {
      "case": {
        "schema_version": "pensieve-judgment/1",
        "case_id": "case-example-1",
        "case_version": 1,
        "owner_id": "fixture-owner",
        "episode_id": "episode-example-1",
        "lineage_group_id": "group-example-1",
        "recorded_at": "2026-09-28T21:00:00+08:00",
        "occurred_at": null,
        "information_cutoff": null,
        "time_precision": "unknown",
        "context": {
          "time_of_day": "晚上",
          "available_minutes": 30,
          "energy": "很低",
          "goal": null,
          "constraints": []
        },
        "options": [
          {
            "option_id": "revise",
            "text": "改方案",
            "duration_minutes": null,
            "origin": "source",
            "confirmed": true
          },
          {
            "option_id": "walk",
            "text": "散步",
            "duration_minutes": null,
            "origin": "source",
            "confirmed": true
          }
        ],
        "question": {
          "question_id": "endorsed",
          "question_version": 1,
          "options_version": 1,
          "type": "choice",
          "task": "predict_endorsed_action",
          "prompt": "如果只按当时知道的信息，你希望选择哪项？"
        },
        "observed_option_id": "walk",
        "outcome": "回来轻松了一点",
        "label": {
          "label_version": 1,
          "answer_id": "answer-example-1",
          "question_id": "endorsed",
          "question_version": 1,
          "options_version": 1,
          "option_id": "revise",
          "source": "user",
          "label_mode": "retrospective_endorsement",
          "label_observed_at": "2026-09-28T21:05:00+08:00"
        },
        "field_evidence": {
          "context.time_of_day": [
            {
              "revision_id": "rev-example-1",
              "segment_id": "seg-example-1",
              "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
              "start": 0,
              "end": 2,
              "quote": "今晚",
              "origin": "user"
            }
          ],
          "context.available_minutes": [
            {
              "revision_id": "rev-example-1",
              "segment_id": "seg-example-1",
              "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
              "start": 2,
              "end": 8,
              "quote": "只剩30分钟",
              "origin": "user"
            }
          ],
          "context.energy": [
            {
              "revision_id": "rev-example-1",
              "segment_id": "seg-example-1",
              "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
              "start": 9,
              "end": 13,
              "quote": "精力很低",
              "origin": "user"
            }
          ],
          "options.revise": [
            {
              "revision_id": "rev-example-1",
              "segment_id": "seg-example-1",
              "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
              "start": 14,
              "end": 17,
              "quote": "改方案",
              "origin": "user"
            }
          ],
          "options.walk": [
            {
              "revision_id": "rev-example-1",
              "segment_id": "seg-example-1",
              "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
              "start": 18,
              "end": 20,
              "quote": "散步",
              "origin": "user"
            }
          ],
          "observed_option_id": [
            {
              "revision_id": "rev-example-1",
              "segment_id": "seg-example-1",
              "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
              "start": 23,
              "end": 28,
              "quote": "我选了散步",
              "origin": "user"
            }
          ],
          "outcome": [
            {
              "revision_id": "rev-example-1",
              "segment_id": "seg-example-1",
              "content_hash": "87c1a7b8f1a2599c7c33e3df4daaab82849109f8a3fb14ebbf57a801b33d1656",
              "start": 29,
              "end": 36,
              "quote": "回来轻松了一点",
              "origin": "user"
            }
          ]
        },
        "status": "approved",
        "usage": {
          "assistance": true,
          "training": true
        },
        "blocking_reasons": [],
        "memory_context": "none"
      },
      "target_format": "agentjev",
      "model_input": null,
      "blocking_reasons": [
        "upstream_contract_unverified"
      ]
    }
  ]
} satisfies components['schemas']['ExportPreviewResponse'];
