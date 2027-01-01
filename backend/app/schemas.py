from typing import Literal
from uuid import UUID
from pydantic import BaseModel,ConfigDict,Field,field_validator


class Command(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)


class Intake(Command):
    external_id:str=Field(min_length=1,max_length=100)
    expected_version:int=Field(default=0,ge=0,strict=True)
    values:dict
    uncertain:list[str]=Field(default_factory=list)

    @field_validator('values')
    @classmethod
    def exact_fields(cls,values):
        def walk(x):
            if isinstance(x,dict):
                if set(x) & {'expected','findings','authorized_lines','authorized_totals','approved_history',
                             'recalculated_totals','decision','match_po','scenario','ground_truth'}:
                    raise ValueError('Observed fields only')
                for child in x.values():
                    walk(child)
            elif isinstance(x,list):
                for child in x:
                    walk(child)
            elif x is not None and not isinstance(x,str):
                raise ValueError('Use normalized text or null, including decimal strings')
        walk(values)
        return values


class Match(Command):
    external_id:str=Field(min_length=1)
    mode:Literal[2,3]


class Decision(Command):
    case_id:UUID
    action:Literal['approve','reject']
    reason:str=Field(min_length=1,max_length=500)
    request_key:str=Field(min_length=1,max_length=100)
