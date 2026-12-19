import { reactive } from 'vue'

/** Lightweight client-side field validation for the local-only demonstration forms. */
export function useFieldValidation<T extends Record<string,string>>(rules: Partial<Record<string,(value:string)=>string>>){
 const errors=reactive({} as Record<string,string>)
 function validate(values:T){let valid=true;for(const key of Object.keys(rules)){const message=rules[key]?.(values[key]||'')||'';errors[key]=message;if(message)valid=false}return valid}
 function clear(key:string){errors[key]=''}
 return {errors,validate,clear}
}
