// Run one of the bot's features from Jenkins ("Build with Parameters"):
//   until  -> python3 main.py --code CODE --until PRICE --duration N
//   fill   -> python3 main.py --code CODE --fill PRICE  --duration N
//   random -> python3 main.py --code CODE --random [--balance] --duration N
//   order  -> python3 main.py --code CODE --side SIDE --price PRICE --lot LOT
//             (one order at an exact price; >50000 lot is auto-split into chunks)
//
// Credentials: upload your .env as a Jenkins "Secret file" credential with ID
// `ajaib-stock-bot-env`. The build copies it to .env in the workspace and
// deletes it (plus api.logs) when the build ends.
//
// Concurrent builds: allowed. Each build has its own workspace, but they all
// share ONE login session file on the agent (AJAIB_SESSION_FILE, outside the
// workspace) guarded by a file lock, so the first build logs in and the others
// reuse that session instead of logging in again and kicking each other out.
// The shared file is kept between builds (it holds tokens; mode 600).
//
// Requires the "Active Choices" plugin (uno-choice). The mode-specific fields
// live in ONE reactive parameter, OPTIONS, that re-renders when MODE changes, so
// only the fields the chosen mode uses are shown:
//   until / fill -> Price, Duration
//   random       -> Balance, Duration
//   order        -> Side, Price, Lot
// Each field is an input named "value"; Active Choices submits them as one
// comma-joined string in that order, which PARSE_OPTIONS below splits back up.

properties([
    parameters([
        choice(name: 'MODE', choices: ['until', 'fill', 'random', 'order'], description: 'Feature to run'),
        string(name: 'CODE', defaultValue: 'BMRI', description: 'Stock code (e.g. BMRI)'),
        [$class: 'DynamicReferenceParameter',
            name: 'OPTIONS',
            description: 'Settings for the selected MODE',
            choiceType: 'ET_FORMATTED_HTML',
            omitValueField: true,
            referencedParameters: 'MODE',
            script: [$class: 'GroovyScript',
                fallbackScript: [classpath: [], sandbox: true,
                    script: '''return "<input name='value' type='text' class='jenkins-input' placeholder='price,duration'>"'''],
                script: [classpath: [], sandbox: true, script: '''
                    def field = { label, help, input ->
                        "<div style='margin-bottom:16px'>" +
                        "<div class='jenkins-form-label'>" + label + "</div>" +
                        "<div class='jenkins-form-description'>" + help + "</div>" +
                        input + "</div>"
                    }
                    def text = { value, placeholder ->
                        "<input name='value' type='text' class='jenkins-input' value='" + value +
                        "' placeholder='" + placeholder + "'>"
                    }
                    def select = { options ->
                        "<select name='value' class='jenkins-select__input'>" +
                        options.collect { "<option value='" + it + "'>" + it + "</option>" }.join("") +
                        "</select>"
                    }
                    def duration = field("Duration", "Stop after N seconds (-1 = no limit, runs until the build is aborted)", text("300", ""))

                    if (MODE == "random") {
                        return field("Balance", "Use --balance (size each side to the bid/ask gap)", select(["false", "true"])) +
                               duration
                    }
                    if (MODE == "order") {
                        return field("Side", "buy (account 1) or sell (account 2)", select(["buy", "sell"])) +
                               field("Price", "Exact order price", text("", "e.g. 4300")) +
                               field("Lot", "Lots to order (above 50000 is split into chunks)", text("1", ""))
                    }
                    // until / fill
                    return field("Price", "Target price", text("", "e.g. 4300")) + duration
                ''']]],
    ])
])

// Splits OPTIONS into the per-mode variables (shared by both shell steps).
// No `def`: a script-binding variable, so the pipeline steps below can read it.
PARSE_OPTIONS = '''
    IFS=',' read -r O1 O2 O3 <<< "${OPTIONS:-}" || true
    O1="${O1// /}"; O2="${O2// /}"; O3="${O3// /}"
    PRICE=""; DURATION=""; BALANCE="false"; SIDE=""; LOT=""
    case "$MODE" in
      until|fill) PRICE="$O1"; DURATION="$O2" ;;
      random)     BALANCE="$O1"; DURATION="$O2" ;;
      order)      SIDE="$O1"; PRICE="$O2"; LOT="$O3" ;;
    esac
'''

pipeline {
    // Change to `agent { label 'your-agent-label' }` to pin a specific agent.
    // The agent needs python3 and network access to the Ajaib staging hosts.
    // Concurrent builds share a session only on the same agent (the session file
    // lives on the agent's disk), so pin one agent if Jenkins has several.
    agent any

    options {
        // Hard cap; also what stops a duration -1 run if nobody aborts it.
        timeout(time: 2, unit: 'HOURS')
        timestamps()
    }

    environment {
        PYTHONUNBUFFERED = '1'  // stream the bot's output live in the console
        // System Python on the agent (no venv). Point at another interpreter if needed.
        PYTHON = 'python3'
        // One session file shared by all builds on this agent (outside the
        // workspace; `~` is expanded by the bot). Real env wins over .env.
        AJAIB_SESSION_FILE = '~/.ajaib-stock-bot/session.json'
    }

    stages {
        stage('Validate inputs') {
            steps {
                script {
                    currentBuild.displayName = "#${env.BUILD_NUMBER} ${params.MODE} ${params.CODE} [${params.OPTIONS}]"
                }
                // Single-quoted: parameters are read from env by the shell, never
                // interpolated by Groovy into the script.
                sh('#!/bin/bash\nset -euo pipefail\n' + PARSE_OPTIONS + '''
                    echo "MODE=$MODE OPTIONS='${OPTIONS:-}'"
                    if ! [[ "$CODE" =~ ^[A-Za-z0-9]+$ ]]; then
                      echo "ERROR: CODE must be letters/digits only (got '$CODE')"; exit 1
                    fi
                    if [[ "$MODE" != "random" ]] && ! [[ "$PRICE" =~ ^[0-9]+$ ]]; then
                      echo "ERROR: Price is required for $MODE and must be a whole number (got '$PRICE')"; exit 1
                    fi
                    if [[ "$MODE" != "order" ]] && ! [[ "$DURATION" =~ ^-?[0-9]+$ ]]; then
                      echo "ERROR: Duration must be a whole number of seconds, or -1 (got '$DURATION')"; exit 1
                    fi
                    if [[ "$MODE" == "random" && "$BALANCE" != "true" && "$BALANCE" != "false" ]]; then
                      echo "ERROR: Balance must be true or false (got '$BALANCE')"; exit 1
                    fi
                    if [[ "$MODE" == "order" ]]; then
                      if [[ "$SIDE" != "buy" && "$SIDE" != "sell" ]]; then
                        echo "ERROR: Side must be buy or sell (got '$SIDE')"; exit 1
                      fi
                      if ! [[ "$LOT" =~ ^[1-9][0-9]*$ ]]; then
                        echo "ERROR: Lot must be a whole number >= 1 (got '$LOT')"; exit 1
                      fi
                    fi
                ''')
            }
        }

        stage('Install dependencies') {
            steps {
                // No venv: use the agent's python3. Skip if requests + python-dotenv
                // are already importable; else install them for the Jenkins user
                // (--user), retrying with --break-system-packages on agents where
                // pip refuses ("externally-managed-environment", Debian/Ubuntu).
                // If the agent has no pip at all (Ubuntu without python3-pip), pip
                // is bootstrapped once for the Jenkins user with the official
                // get-pip.py; later builds reuse it from ~/.local.
                sh '''#!/bin/bash
                    set -euo pipefail
                    "$PYTHON" --version
                    if "$PYTHON" -c "import requests, dotenv" 2>/dev/null; then
                      echo "requests + python-dotenv already installed"
                      exit 0
                    fi
                    # Built-in pip installer first (no download); Ubuntu usually disables
                    # it for the system python, so fall through to get-pip.py.
                    if ! "$PYTHON" -m pip --version >/dev/null 2>&1; then
                      echo "pip not found for $PYTHON - trying: $PYTHON -m ensurepip --user"
                      "$PYTHON" -m ensurepip --user || true
                    fi
                    if ! "$PYTHON" -m pip --version >/dev/null 2>&1; then
                      echo "pip still not found - bootstrapping it for this user (get-pip.py)"
                      "$PYTHON" -c "import urllib.request; urllib.request.urlretrieve('https://bootstrap.pypa.io/get-pip.py', 'get-pip.py')"
                      "$PYTHON" get-pip.py --user \
                        || "$PYTHON" get-pip.py --user --break-system-packages
                      rm -f get-pip.py
                    fi
                    "$PYTHON" -m pip --version
                    "$PYTHON" -m pip install --user -r requirements.txt \
                      || "$PYTHON" -m pip install --user --break-system-packages -r requirements.txt
                '''
            }
        }

        stage('Run bot') {
            steps {
                withCredentials([file(credentialsId: 'ajaib-stock-bot-env', variable: 'ENV_FILE')]) {
                    sh('#!/bin/bash\nset -euo pipefail\n' + PARSE_OPTIONS + '''
                        umask 077
                        cp "$ENV_FILE" .env

                        CODE="$(printf '%s' "$CODE" | tr '[:lower:]' '[:upper:]')"  # bmri -> BMRI
                        args=(--code "$CODE")
                        case "$MODE" in
                          until)  args+=(--until "$PRICE" --duration "$DURATION") ;;
                          fill)   args+=(--fill "$PRICE" --duration "$DURATION") ;;
                          random) args+=(--random --duration "$DURATION")
                                  if [[ "$BALANCE" == "true" ]]; then args+=(--balance); fi ;;
                          order)  args+=(--side "$SIDE" --price "$PRICE" --lot "$LOT") ;;
                        esac
                        echo "$PYTHON main.py ${args[*]}"
                        "$PYTHON" main.py "${args[@]}"
                    ''')
                }
            }
        }
    }

    post {
        always {
            // The shared session file (AJAIB_SESSION_FILE) is NOT deleted: other
            // builds may be using it, and the next build reuses it.
            sh 'rm -f .env api.logs get-pip.py'
        }
    }
}
