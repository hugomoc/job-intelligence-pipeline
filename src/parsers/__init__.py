from src.parsers.builtin import parse_builtin_email
from src.parsers.glassdoor import parse_glassdoor_email
from src.parsers.indeed import parse_indeed_email
from src.parsers.bebee import parse_bebee_email
from src.parsers.dice import parse_dice_email
from src.parsers.jobleads import parse_jobleads_email
from src.parsers.joblookup import parse_joblookup_email
from src.parsers.jobright import parse_jobright_email
from src.parsers.jobot import parse_jobot_email
from src.parsers.ladders import parse_ladders_email
from src.parsers.lensa import parse_lensa_email
from src.parsers.levels import parse_levels_email
from src.parsers.linkedin import parse_linkedin_email
from src.parsers.remotehunter import parse_remotehunter_email
from src.parsers.welcometothejungle import parse_welcometothejungle_email
from src.parsers.wellfound import parse_wellfound_email
from src.parsers.ziprecruiter import parse_ziprecruiter_email


__all__ = [
    "parse_builtin_email",
    "parse_bebee_email",
    "parse_dice_email",
    "parse_glassdoor_email",
    "parse_indeed_email",
    "parse_jobleads_email",
    "parse_joblookup_email",
    "parse_jobright_email",
    "parse_jobot_email",
    "parse_ladders_email",
    "parse_lensa_email",
    "parse_levels_email",
    "parse_linkedin_email",
    "parse_remotehunter_email",
    "parse_welcometothejungle_email",
    "parse_wellfound_email",
    "parse_ziprecruiter_email",
]
