// Run one of the bot's three big features from Jenkins ("Build with Parameters"):
//   until  -> python main.py --code CODE --until PRICE --duration N
//   fill   -> python main.py --code CODE --fill PRICE  --duration N
//   random -> python main.py --code CODE --random [--balance] --duration N
//
// Credentials: upload your .env as a Jenkins "Secret file" credential with ID
// `ajaib-stock-bot-env`. The build copies it to .env in the workspace and
// deletes it (plus .session.json / api.logs) when the build ends.

pipeline {
    // Change to `agent { label 'your-agent-label' }` to pin a specific agent.
    // The agent needs python3 and network access to the Ajaib staging hosts.
    agent any

    parameters {
        choice(name: 'MODE', choices: ['until', 'fill', 'random'], description: 'Feature to run')
        string(name: 'CODE', defaultValue: 'BMRI', description: 'Stock code (e.g. BMRI)')
        string(name: 'PRICE', defaultValue: '', description: 'Target price — required for until / fill, ignored by random')
        string(name: 'DURATION', defaultValue: '300', description: 'Stop after N seconds (-1 = no limit, runs until the build is aborted)')
        booleanParam(name: 'BALANCE', defaultValue: false, description: 'random only: use --balance (size each side to the bid/ask gap)')
    }

    options {
        // Hard cap; also what stops a DURATION=-1 run if nobody aborts it.
        timeout(time: 2, unit: 'HOURS')
        timestamps()
        // Two runs of the same job would share one workspace .env / venv.
        disableConcurrentBuilds()
    }

    environment {
        PYTHONUNBUFFERED = '1'  // stream the bot's output live in the console
    }

    stages {
        stage('Validate inputs') {
            steps {
                script {
                    currentBuild.displayName = "#${env.BUILD_NUMBER} ${params.MODE} ${params.CODE}" +
                        (params.MODE == 'random' ? (params.BALANCE ? ' balance' : '') : " @ ${params.PRICE}") +
                        " (${params.DURATION}s)"
                }
                // Single-quoted: parameters are read from env by the shell, never
                // interpolated by Groovy into the script.
                sh '''#!/bin/bash
                    set -euo pipefail
                    if ! [[ "$CODE" =~ ^[A-Za-z0-9]+$ ]]; then
                      echo "ERROR: CODE must be letters/digits only (got '$CODE')"; exit 1
                    fi
                    if ! [[ "$DURATION" =~ ^-?[0-9]+$ ]]; then
                      echo "ERROR: DURATION must be a whole number of seconds, or -1 (got '$DURATION')"; exit 1
                    fi
                    if [[ "$MODE" != "random" ]] && ! [[ "$PRICE" =~ ^[0-9]+$ ]]; then
                      echo "ERROR: PRICE is required for $MODE and must be a whole number (got '$PRICE')"; exit 1
                    fi
                '''
            }
        }

        stage('Set up Python venv') {
            steps {
                sh './setup.sh'
            }
        }

        stage('Run bot') {
            steps {
                withCredentials([file(credentialsId: 'ajaib-stock-bot-env', variable: 'ENV_FILE')]) {
                    sh '''#!/bin/bash
                        set -euo pipefail
                        umask 077
                        cp "$ENV_FILE" .env

                        CODE="$(printf '%s' "$CODE" | tr '[:lower:]' '[:upper:]')"  # bmri -> BMRI
                        args=(--code "$CODE" --duration "$DURATION")
                        case "$MODE" in
                          until)  args+=(--until "$PRICE") ;;
                          fill)   args+=(--fill "$PRICE") ;;
                          random) args+=(--random)
                                  if [[ "$BALANCE" == "true" ]]; then args+=(--balance); fi ;;
                        esac
                        echo "python main.py ${args[*]}"
                        ./venv/bin/python main.py "${args[@]}"
                    '''
                }
            }
        }
    }

    post {
        always {
            sh 'rm -f .env .session.json api.logs'
        }
    }
}
