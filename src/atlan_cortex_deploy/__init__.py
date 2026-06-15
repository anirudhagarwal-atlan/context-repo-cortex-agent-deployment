"""atlan-cortex-deploy.

Download Atlan Context Studio repositories and deploy them to Snowflake as
Cortex Agents: each repo's Cortex Analyst semantic model is staged and wired as
a text-to-SQL tool, and each repo's skill playbooks are staged and attached as
native Cortex Agent skills.
"""

__version__ = "0.1.0"
